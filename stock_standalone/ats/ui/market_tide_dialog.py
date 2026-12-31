# -*- coding: utf-8 -*-
"""全局潮汐：高颜值暗黑 3D 地形热力曲面 / 霓虹波浪双模引擎与高交互板块资金雷达。"""
from __future__ import annotations

import logging
import math
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PyQt6.QtCore import (QAbstractTableModel, QByteArray, QEvent, QItemSelectionModel, QModelIndex, QObject, QPoint, QPointF, QRect, QRectF,
                          QRunnable, Qt, QThreadPool, QTimer, pyqtSignal)
from PyQt6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QPushButton,
                             QSlider, QSplitter, QTableView, QToolTip, QVBoxLayout, QWidget)

try:
    from pyqtgraph.functions import arrayToQPath as _array_to_qpath
except Exception:
    _array_to_qpath = None

try:
    from ats.ui.styles import load_config_node as _load_cfg_node
    from ats.ui.styles import save_config_nodes as _save_cfg_nodes
    from ats.ui.styles import save_config_nested_nodes as _save_cfg_nested
    from ats.ui.styles import setup_header_persistence as _setup_hdr_persist
except Exception:
    _load_cfg_node = _save_cfg_nodes = _save_cfg_nested = _setup_hdr_persist = None

try:
    from sys_utils import get_app_root, get_conf_path
except Exception:
    get_app_root = get_conf_path = None

from ats.fusion.market_tide import CONTINUOUS_OPEN, MINUTES, SPLIT, TideSource, _LiveQuoteBatch, _frame_trade_dates, minute_label
from ats.fusion.tide_discovery import (
    SECTOR_TIERS, SIGNAL_LABELS, STOCK_PHASES, STOCK_TIERS,
    discovery_rank, industry_launch_candidates, latest_shadow_signal, recent_launches, signal_at, signals_at,
    TIDE_CONFIRMED_KIND, TIDE_CONFIRMED_LABEL, tide_voice_played_at,
)
from ats.ui.market_tide_multiday import (
    LIVE_WATER_DEFAULT_DAYS, LIVE_WATER_MAX_DAYS, LIVE_WATER_METRICS,
    REPLAY_OPENING_MINUTES, STOCK_TRACK_KEYS, LiveWaterHistory,
    chain_stock_series, opening_bridges,
)
from ats.ui.market_tide_stock_catch import StockCatchDialog
from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock

log = logging.getLogger(__name__)
TOP_COLORS = ('#ff5e57', '#ff9f43', '#38bdf8', '#2ecc71', '#c084fc')
FLAT_SELECTED_COLOR = '#facc15'
FLAT_HIGHLIGHT_COLORS = ('#38bdf8', '#c084fc', '#ff9f43', '#22d3ee', '#f472b6')
STOCK_OVERLAY_COLORS = ('#ff4d94', '#a78bfa', '#f59e0b', '#22d3ee', '#34d399', '#fb7185', '#60a5fa')
_TIDE_FAVORITES_NODE = 'market_tide_stock_favorites_v1'
_STOCK_CODE_PATTERN = re.compile(r'(?<![0-9])[0-9]{6}(?![0-9])')


def _replay_previous_day(terrain, slot):
    if terrain is not None and len(terrain.days) > 1 and slot < REPLAY_OPENING_MINUTES:
        return terrain.days[-2]
    return None


def _replay_reference_time(frame, slot, previous_day):
    if previous_day and frame and frame['day'] == previous_day and slot >= len(MINUTES) - REPLAY_OPENING_MINUTES:
        return f'{previous_day[5:]} {minute_label(slot)}'
    return ''

_DARK_QSS = """
QDialog, QWidget {
    background-color: #081119;
    color: #d9e6f0;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 9.5pt;
}
QComboBox, QLineEdit {
    background-color: #10202e;
    color: #e6f2fa;
    border: 1px solid #233f56;
    border-radius: 4px;
    padding: 3px 8px;
    min-height: 22px;
}
QComboBox:hover, QLineEdit:focus {
    border-color: #38bdf8;
}
QComboBox QAbstractItemView {
    background-color: #0e1a26;
    color: #e6f2fa;
    selection-background-color: #1d4ed8;
}
QPushButton {
    background-color: #122536;
    color: #cfe3f0;
    border: 1px solid #244058;
    border-radius: 4px;
    padding: 3px 10px;
    min-height: 22px;
}
QPushButton:hover {
    border-color: #38bdf8;
    background-color: #163046;
}
QPushButton:checked {
    background-color: #0e4a6d;
    border-color: #38bdf8;
    color: #ffffff;
    font-weight: bold;
}
QTableView {
    background-color: #0b1621;
    alternate-background-color: #0f1d2b;
    color: #d7e5ef;
    gridline-color: #172b3c;
    border: 1px solid #1b3246;
    border-radius: 4px;
    selection-background-color: #1a3d5c;
    selection-color: #ffffff;
}
QHeaderView::section {
    background-color: #112232;
    color: #8eb8d0;
    border: none;
    border-right: 1px solid #1a3247;
    border-bottom: 1px solid #1e3a52;
    padding: 4px 6px;
    font-weight: bold;
}
QHeaderView::section:hover {
    background-color: #183249;
    color: #38bdf8;
}
QSlider::groove:horizontal {
    height: 6px;
    background: #142838;
    border-radius: 3px;
}
QSlider::sub-page:horizontal {
    background: #0284c7;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: #38bdf8;
    border: 1px solid #bae6fd;
    width: 14px;
    margin: -4px 0;
    border-radius: 7px;
}
QSplitter::handle {
    background-color: #162b3d;
    width: 4px;
}
QToolTip {
    background-color: #0d1d2b;
    color: #e2f1fa;
    border: 1px solid #38bdf8;
    padding: 4px 8px;
    border-radius: 4px;
}
"""


def _build_thermal_lut() -> List[QColor]:
    """256 级专业金融热力色谱：深海蓝(低洼) -> 靛青 -> 碧绿 -> 暖黄 -> 炽红(高热)。"""
    stops = (
        (0.00, (12, 42, 108)),
        (0.25, (0, 114, 178)),
        (0.50, (22, 181, 162)),
        (0.76, (245, 185, 45)),
        (1.00, (255, 59, 48)),
    )
    lut: List[QColor] = []
    for idx in range(256):
        x = idx / 255.0
        for j in range(len(stops) - 1):
            x0, c0 = stops[j]
            x1, c1 = stops[j + 1]
            if x <= x1:
                t = (x - x0) / max(1e-9, x1 - x0)
                r = int(c0[0] + (c1[0] - c0[0]) * t)
                g = int(c0[1] + (c1[1] - c0[1]) * t)
                b = int(c0[2] + (c1[2] - c0[2]) * t)
                lut.append(QColor(r, g, b))
                break
    return lut


_THERMAL_LUT = _build_thermal_lut()
_SURFACE_BRUSHES = [QBrush(QColor(c.red(), c.green(), c.blue(), 228)) for c in _THERMAL_LUT]
_BASE_BRUSHES = [QBrush(QColor(c.red(), c.green(), c.blue(), 68)) for c in _THERMAL_LUT]

_CLR_POS = QColor('#ff6b6b')
_CLR_NEG = QColor('#4cd964')
_CLR_NEU = QColor('#cbd5e1')
_CLR_MUTED = QColor('#64748b')
_CLR_SUS_HI = QColor('#f7b731')
_CLR_SUS_MID = QColor('#7dd3fc')
_CLR_TOP_BG_A = QColor(36, 26, 22, 180)
_CLR_TOP_BG_B = QColor(18, 34, 48, 175)
_TOP_QCOLORS = [QColor(c) for c in TOP_COLORS]


def _thermal_color(norm_val: float, alpha: int = 235) -> QColor:
    idx = max(0, min(255, int(round(norm_val * 255.0))))
    c = QColor(_THERMAL_LUT[idx])
    c.setAlpha(alpha)
    return c


_KIND_MASK_CACHE: Dict[Tuple[int, str], Optional[np.ndarray]] = {}


def _kind_mask(data: Optional[dict], filter_mode: str) -> Optional[np.ndarray]:
    if not data or filter_mode == 'all':
        return None
    key = (id(data), filter_mode)
    cached = _KIND_MASK_CACHE.get(key)
    if cached is not None:
        return cached
    kinds = data.get('sector_kinds')
    if not kinds:
        return None
    mask = np.array([k == filter_mode for k in kinds], dtype=bool)
    if len(_KIND_MASK_CACHE) >= 16:
        _KIND_MASK_CACHE.clear()
    _KIND_MASK_CACHE[key] = mask
    return mask


def _metric_matrix(data: dict, metric_mode: str, slot: Optional[int] = None) -> Tuple[np.ndarray, float]:
    def has_data(matrix):
        return matrix is not None and np.isfinite(matrix if slot is None else matrix[:slot + 1]).any()

    def _fallback_base():
        m = data.get('cum_heat')
        if has_data(m):
            return m, float(data.get('cum_peak') or data.get('day_peak') or 0.8)
        m = data.get('heat')
        return m, float(data.get('day_peak') or 0.8)

    if metric_mode == 'tide_level':
        mat = data.get('tide_level')
        if has_data(mat):
            return mat, max(1.5, float(data.get('tide_peak') or 2.0))
        mat = data.get('day_pct')
        if has_data(mat):
            return mat, max(1.5, float(data.get('tide_peak') or 2.0))
        m, pk = _fallback_base()
        return m, max(0.8, pk)
    if metric_mode == 'lift':
        mat = data.get('lift')
        if has_data(mat):
            return mat, max(1.5, float(data.get('lift_peak') or 1.5))
        m, pk = _fallback_base()
        return m, max(0.8, pk)
    if metric_mode in ('heat_smooth', 'heat'):
        mat = data.get('heat_smooth') if metric_mode == 'heat_smooth' else None
        if not has_data(mat):
            mat = data.get('heat')
        pk = float(data.get('heat_smooth_peak') or data.get('day_peak') or 0.8)
        return mat, max(0.8, pk)
    if metric_mode == 'cum_heat':
        m, pk = _fallback_base()
        return m, max(0.8, pk)
    if metric_mode == 'flow':
        mat = data.get('flow')
        if mat is None:
            mat = data.get('heat')
        return mat, max(1.0, float(data.get('flow_peak') or 1.0))
    # 默认 vwap_bias：以当日 VWAP 为 0.0% 水平尺
    mat = data.get('vwap_bias')
    if mat is None:
        mat = np.full((len(data.get('minutes', MINUTES)), len(data.get('sectors', ()))), np.nan, dtype=np.float32)
    return mat, max(1.5, float(data.get('vwap_peak') or 1.5))


def _metric_value(frame, key, slot, index, fallback=float('nan')):
    matrix = frame.get(key)
    if matrix is None:
        return fallback
    value = matrix[slot, index]
    return value if np.isfinite(value) else fallback


def _stock_ruler_prices(frame, slot, index):
    """从同一时点的现价及百分比反推价格，不把推算值当作原始报价。"""
    price = _metric_value(frame, 'prices', slot, index)
    day = _metric_value(frame, 'day_pct_stock', slot, index)
    bias = _metric_value(frame, 'vwap_bias_stock', slot, index)
    previous = price / (1 + day / 100) if np.isfinite(price) and price > 0 and np.isfinite(day) and 1 + day / 100 > 0 else float('nan')
    average = price / (1 + bias / 100) if np.isfinite(price) and price > 0 and np.isfinite(bias) and 1 + bias / 100 > 0 else float('nan')
    return price, previous, average


def _ruler_baseline_text(frame, slot, index, mode, value):
    _, previous, average = _stock_ruler_prices(frame, slot, index)
    if mode == 'vwap_bias' and np.isfinite(previous) and np.isfinite(average):
        relation = '低' if value < 0 else ('高' if value > 0 else '等于')
        return f'昨收≈{previous:.2f} · {relation}均{abs(value):.1f}%'
    label = '昨收/均' if mode == 'vwap_bias' else '均/昨收'
    return f'{label} {value:+.1f}%'


def _momentum_value_text(frame, slot, index, momentum):
    """动能与当日涨幅同屏；两者单位和含义不同。"""
    change = _metric_value(frame, 'day_pct', slot, index)
    m = f'{momentum:+.2f}' if np.isfinite(momentum) else '—'
    d = f'{change:+.2f}%' if np.isfinite(change) else '—'
    return f'5m {m} · 日 {d}'


def _structure_text(frame, prefix, slot, index):
    score = _metric_value(frame, f'{prefix}_score', slot, index)
    first = int(_metric_value(frame, f'{prefix}_first', slot, index, -1))
    if not np.isfinite(score):
        return '—'
    when = minute_label(first) if first >= 0 else '—'
    return f'{score:.0f} · {when}'


def _score_text(frame, key, slot, index):
    value = _metric_value(frame, key, slot, index)
    return f'{value:.0f}' if np.isfinite(value) else '—'


def _tide_signal_label(event):
    if event[2] == 'SHADOW':
        return {
            'V3_SHADOW_PRE_ARMED': '影子预备', 'V3_SHADOW_WAIT_PULLBACK': '等首回踩',
            'V3_SHADOW_PRICE_ONLY': '触带待确认', TIDE_CONFIRMED_KIND: TIDE_CONFIRMED_LABEL,
            'V3_SHADOW_EXPIRED': '影子超时', 'V3_SHADOW_REVOKED': '影子撤销',
            'V3_SHADOW_EXIT_WATCH': '影子离场观察', 'V3_SHADOW_SHADOW_EXIT': '影子离场',
        }.get(event[4], SIGNAL_LABELS['SHADOW'])
    return SIGNAL_LABELS[event[2]]


def _stock_state(d, slot, index):
    code = d['codes'][index]
    phase = int(_metric_value(d, 'stock_phase', slot, index, 0))
    event = signal_at(d, slot, code)
    if event and event[2] in ('P0_PROTECT', 'VETO'):
        return SIGNAL_LABELS[event[2]]
    tier = int(_metric_value(d, 'stock_tier', slot, index, 0))
    if tier in (2, 4, 5, 6) and phase != 5:
        return STOCK_TIERS[tier]
    return STOCK_PHASES[phase]


def _stock_catch_state(d, slot, index):
    state = _stock_state(d, slot, index)
    if state in ('系统保护', '融合否决', '结构转弱'):
        return state
    shadow = latest_shadow_signal(d, slot, d['codes'][index])
    return _tide_signal_label(shadow) if shadow else state


def _anomaly_flag_labels(flags: int) -> List[str]:
    labels: List[str] = []
    if flags & 1:
        labels.append('光脚守低')
    if flags & 2:
        labels.append('放量异动')
    if flags & 4:
        labels.append('前缩今放')
    if flags & 8:
        labels.append('早盘先手')
    if flags & 16:
        labels.append('强锁领涨')
    if flags & 32:
        labels.append('情绪领航')
    if flags & 64:
        labels.append('破前高/多日尺')
    return labels


def _stock_tip(d, slot, index):
    code = d['codes'][index]
    active_signal = signal_at(d, slot, code)
    blocked = active_signal and active_signal[2] in ('P0_PROTECT', 'VETO')
    phase = int(_metric_value(d, 'stock_phase', slot, index, 0))
    support = _metric_value(d, 'stock_support', slot, index)
    trigger = _metric_value(d, 'stock_trigger', slot, index)
    drawdown = _metric_value(d, 'stock_drawdown', slot, index)
    tier = int(_metric_value(d, 'stock_tier', slot, index, 0))
    parts = [f"{d['names'][index]} · {STOCK_TIERS[tier]} · {STOCK_PHASES[phase]}",
             f"结构 {_score_text(d, 'stock_structure', slot, index)} · 时序 {_score_text(d, 'stock_timing', slot, index)}",
             f"综合分 / 首见 {_structure_text(d, 'stock', slot, index)}"]
    px = _metric_value(d, 'prices', slot, index)
    day = _metric_value(d, 'day_pct_stock', slot, index)
    bias = _metric_value(d, 'vwap_bias_stock', slot, index)
    if np.isfinite(px) and px > 0 and np.isfinite(bias) and 1 + bias / 100 > 0:
        model_vwap = px / (1 + bias / 100)
        parts.append(f'现价 {px:.2f} · 模型均价约 {model_vwap:.2f} · 距均 {bias:+.2f}%')
        parts.append('模型均价可能含采样估算或降级均价，不等同交易软件逐笔均价')
        if np.isfinite(day) and 1 + day / 100 > 0:
            previous = px / (1 + day / 100)
            parts.append(f'昨收约 {previous:.2f} · 昨收相对模型均价 {(previous / model_vwap - 1) * 100:+.2f}% · 当日 {day:+.2f}%')
    else:
        parts.append('水尺或现价缺失，无法判断相对均价位置')
    anom = _metric_value(d, 'stock_anomaly', slot, index)
    a_flags = int(_metric_value(d, 'stock_anomaly_flags', slot, index, 0))
    svr = _metric_value(d, 'stock_vol_ratio', slot, index)
    if np.isfinite(anom) or a_flags:
        tag_txt = '·'.join(_anomaly_flag_labels(a_flags)) or '常规'
        svr_txt = f' · 量比 {svr:.2f}' if np.isfinite(svr) else ''
        anom_txt = f'{anom:.0f}' if np.isfinite(anom) else '—'
        parts.append(f'四维异动 {anom_txt} ({tag_txt}){svr_txt}')
    amount = _metric_value(d, 'amounts', slot, index)
    if np.isfinite(amount) and amount > 0:
        parts.append(f'采样额 {amount / 1e4:.0f} 万')
    if np.isfinite(drawdown):
        parts.append(f'本轮回撤 {drawdown:.2f}%')
    if np.isfinite(support) and np.isfinite(trigger):
        parts.append(f'启动参考 {trigger:.2f} · 结构失效位 {support:.2f}')
        px = _metric_value(d, 'prices', slot, index)
        entry_vwap = _metric_value(d, 'stock_setup_vwap', slot, index)
        wave = int(_metric_value(d, 'stock_wave', slot, index, -1))
        if np.isfinite(px) and np.isfinite(entry_vwap) and phase in (1, 2, 3) and not blocked:
            from ats.resonance_funnel import compute_dynamic_buy_zone
            zone = compute_dynamic_buy_zone(code, trigger, entry_vwap, support, 'tide_launch')
            if zone['valid']:
                minutes = d['minutes']
                if px > zone['buy_hi']:
                    timing = '已越上沿 · 等回踩'
                elif px < zone['buy_lo']:
                    timing = '低于启动位 · 等收复'
                elif wave >= 0 and int(minutes[slot]) - int(minutes[wave]) <= 2:
                    timing = '启动窗内 · 待盘口确认'
                else:
                    timing = '启动窗已过 · 回踩观察'
                parts.append(f"研究价带 {zone['buy_lo']:.2f}–{zone['buy_hi']:.2f} · {timing}")
    recent = sorted(signals_at(d, slot, code), key=lambda event: (event[1], event[0]), reverse=True)
    shown = set()
    for event in recent:
        ts, _, tier, source, detail = event
        key = tier, source
        if key in shown:
            continue
        shown.add(key)
        minute = int((ts - d['start']) // 60)
        parts.append(f'{minute // 60:02d}:{minute % 60:02d} {_tide_signal_label(event)} · {source} · {detail}')
        if len(shown) == 3:
            break
    return '\n'.join(parts)


def _stock_order(d, slot, group, sid=None):
    scores = d.get('stock_score')
    if scores is None:
        return np.array([], dtype=int)
    values = discovery_rank(d, 'stock', slot, group)
    leaders = d.get('sector_lead')
    if leaders is not None and sid is not None:
        values += 10 * (group == leaders[slot, sid])
    valid = np.isfinite(values)
    # 同一板块内的结构领跑与盘口状态分开。既有信号只用于有行情证据的同组候选。
    signals = d.get('signals')
    if signals and valid.any():
        codes = d['codes']
        for i in np.flatnonzero(valid):
            code = codes[group[i]]
            evidence = signal_at(d, slot, code) if code in signals else None
            if evidence and evidence[2] in ('P0_PROTECT', 'VETO'):
                values[i] -= 40
            elif evidence and evidence[2] in ('P1_ACTION', 'FUSION'):
                values[i] += 5 if evidence[2] == 'P1_ACTION' else 3
    return group[valid][np.argsort(-values[valid], kind='stable')]


def _lead_at(d, slot, index):
    return (str(d['codes'][index]), str(d['names'][index]),
            float(_metric_value(d, 'day_pct_stock', slot, index)),
            float(_metric_value(d, 'prices', slot, index)), _stock_state(d, slot, index))


def _structural_lead_order(d, slot, group, sid=None):
    """板块内四维异动+结构强度龙头排序：融合时间(光脚先手)/力度(超额锁仓)/量能(放量)/情绪(共振)与系统台账信号。"""
    struct = d.get('stock_structure')
    scores = d.get('stock_score')
    anom_mat = d.get('stock_anomaly')
    if struct is None and scores is None and anom_mat is None:
        return np.array([], dtype=int)
    s_val = np.nan_to_num(struct[slot, group], nan=-1e6) if struct is not None else np.zeros(len(group), dtype=np.float32)
    c_val = np.nan_to_num(scores[slot, group], nan=-1e6) if scores is not None else np.zeros(len(group), dtype=np.float32)
    if anom_mat is not None:
        a_val = np.nan_to_num(anom_mat[slot, group], nan=0.0)
        values = 0.50 * a_val + 0.30 * s_val + 0.20 * c_val
    else:
        values = 0.65 * s_val + 0.35 * c_val
    base_arr = anom_mat[slot, group] if anom_mat is not None else (struct[slot, group] if struct is not None else scores[slot, group])
    valid = np.isfinite(base_arr)
    if not valid.any() and (struct is not None or scores is not None):
        alt_arr = struct[slot, group] if struct is not None else scores[slot, group]
        valid = np.isfinite(alt_arr)
    tiers = d.get('stock_tier')
    if tiers is not None:
        t_arr = tiers[slot, group]
        valid &= (t_arr != 5)
        values = values + np.where(np.isin(t_arr, (1, 2, 3)), 3.0, 0.0)
    ol_mat = d.get('open_low_stock')
    if ol_mat is not None:
        ol_arr = ol_mat[slot, group].astype(np.int32)
        values = values + np.where((ol_arr & 1) > 0, 6.0, 0.0)
    svr_mat = d.get('stock_vol_ratio')
    if svr_mat is not None:
        svr_arr = np.nan_to_num(svr_mat[slot, group], nan=1.0)
        values = values + np.where(svr_arr >= 1.6, 4.0, 0.0)
    leaders = d.get('sector_lead')
    if leaders is not None and sid is not None:
        values = values + 5.0 * (group == leaders[slot, sid])
    signals = d.get('signals')
    if signals and valid.any():
        codes = d['codes']
        for i in np.flatnonzero(valid):
            code = codes[group[i]]
            evidence = signal_at(d, slot, code) if code in signals else None
            if not evidence:
                continue
            tier_lbl = evidence[2]
            if tier_lbl in ('P0_PROTECT', 'VETO'):
                values[i] -= 100.0
            elif tier_lbl == 'P1_ACTION':
                values[i] += 12.0
            elif tier_lbl == 'FUSION':
                values[i] += 10.0
            elif tier_lbl == 'SHADOW':
                values[i] += 8.0
            elif tier_lbl == 'P2_WATCH':
                values[i] += 5.0
    return group[valid][np.argsort(-values[valid], kind='stable')]


def _pick_actionable_lead(d: dict, sid: int, slot: int) -> Tuple[str, str, float, float, str]:
    groups = d.get('groups') or ()
    if 0 <= sid < len(groups):
        order = _stock_order(d, slot, groups[sid], sid)
        if len(order):
            return _lead_at(d, slot, int(order[0]))
    return '', '', float('nan'), float('nan'), '—'


def _sector_jaccard(groups: tuple, s1: int, s2: int) -> float:
    g1, g2 = groups[s1], groups[s2]
    intersection = int(np.isin(g1, g2, assume_unique=True).sum())
    return intersection / max(1, len(g1) + len(g2) - intersection)


def _sector_label(name):
    name = str(name)
    return name.removeprefix('[行业]').rsplit('-', 1)[-1] if name.startswith('[行业]') else name


def _sector_sample_amount(data, slot, sid):
    amounts = data.get('amounts')
    groups = data.get('groups') or ()
    if amounts is None or not 0 <= sid < len(groups):
        return float('nan')
    values = amounts[slot, groups[sid]]
    valid = np.isfinite(values) & (values > 0)
    return float(values[valid].sum(dtype=np.float64)) if valid.any() else float('nan')


def _sample_amount_text(amount):
    if not np.isfinite(amount):
        return '—'
    return f'{amount / 1e8:.2f}亿' if amount >= 1e8 else f'{amount / 1e4:.0f}万'


def _catch_item(d, slot, sid, lead, *, pin=None):
    phase = int(_metric_value(d, 'sector_phase', slot, sid, 0))
    tier = int(_metric_value(d, 'sector_tier', slot, sid, phase))
    first = int(_metric_value(d, 'sector_first', slot, sid, -1))
    score = _metric_value(d, 'sector_score', slot, sid)
    peers = int(_metric_value(d, 'sector_peers', slot, sid, 0))
    vb = _metric_value(d, 'vwap_bias', slot, sid)
    dp = _metric_value(d, 'day_pct', slot, sid)
    vr = _metric_value(d, 'vol_ratio', slot, sid)
    badge = ('观察', '起势', '扩散', '延续', '降温', '失效')[tier]
    color = ('#38bdf8', '#f7b731', '#fb9062', '#ff6b6b', '#91a4b7', '#91a4b7')[tier]
    tau = first if first >= 0 else slot
    note = f"{_score_text(d, 'sector_structure', slot, sid)}/{_score_text(d, 'sector_timing', slot, sid)} · {peers}股"
    code, name, pct, price, state = lead
    shadow = latest_shadow_signal(d, slot, code) if code else None
    if pin:
        tau = int(pin.get('pin_slot', slot))
        old_px = float(pin.get('pin_lead_px', float('nan')))
        delta = f' {100 * (price / old_px - 1):+.1f}%' if np.isfinite(price) and old_px > 0 else ''
        badge, color, note = '📌追踪', '#fbbf24', f'标{minute_label(tau)}{delta}'
    ticks = np.unique(np.r_[np.arange(0, slot + 1, max(1, (slot + 47) // 48)), slot])
    curve = d.get('tide_level')
    if curve is None:
        curve = d.get('vwap_bias')
    vr_mat = d.get('vol_ratio')
    align = None
    if code:
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            align = CatcherAlignmentEngine.get_instance().get_stock_alignment(code)
        except Exception:
            align = None
    return dict(
        sid=sid, sector=d['sectors'][sid], kind='PIN' if pin else 'STRUCT',
        badge=badge, color=color, tau=tau, note=note, day_pct=dp, vwap_bias=vb, vol_ratio=vr,
        lead_code=code, lead_name=name, lead_pct=pct, lead_px=price, op_state=state,
        shadow_label=_tide_signal_label(shadow) if shadow else '',
        voice_played=bool(code and tide_voice_played_at(d, slot, code) is not None),
        struct_score=score, pinned=bool(pin), pin_slot=tau,
        gradient_label=(align.get('gradient_label', '') if align else ''),
        resonance_badge=(align.get('resonance_badge', '') if align else ''),
        days_tracked=int(align.get('days_tracked', 1)) if align else 1,
        cum_return_pct=float(align.get('cum_return_pct', 0.0)) if align else 0.0,
        profit_state=(align.get('profit_state', '') if align else ''),
        sector_follow_strength=float(align.get('sector_follow_strength', 0.0)) if align else 0.0,
        curve=curve[ticks, sid] if curve is not None else np.full(len(ticks), np.nan),
        vr_curve=vr_mat[ticks, sid] if vr_mat is not None else None, ticks=ticks,
    )


def compute_v3_catch_items(
    d: Optional[dict], slot: int, kmask: Optional[np.ndarray] = None,
    pinned_tracks: Optional[Dict[int, dict]] = None, pinned_only: bool = False,
) -> List[dict]:
    if not d or slot < 0 or not d.get('sectors'):
        return []
    groups = d['groups']
    allowed = kmask if kmask is not None else np.ones(len(groups), dtype=bool)
    code_index = {code: index for index, code in enumerate(d['codes'])} if pinned_tracks else {}
    pins = []
    for sid, pin in (pinned_tracks or {}).items():
        if not (0 <= sid < len(groups)) or not allowed[sid] or int(pin.get('pin_slot', slot)) > slot:
            continue
        lead = code_index.get(pin.get('lead_code'))
        quote = _lead_at(d, slot, lead) if lead is not None else _pick_actionable_lead(d, sid, slot)
        pins.append(_catch_item(d, slot, sid, quote, pin=pin))
    if pinned_only or len(pins) >= 5:
        return pins[:5]
    seats = list(pins[:3])
    score = d.get('sector_score')
    if score is None:
        return seats
    values = discovery_rank(d, 'sector', slot, slice(None))
    sec_anom = d.get('sector_anomaly')
    if sec_anom is not None:
        sec_a_vals = np.nan_to_num(sec_anom[slot], nan=0.0)
        catch_sec = np.where(np.isfinite(values), 0.60 * values + 0.40 * sec_a_vals, values)
    else:
        catch_sec = values
    candidates = np.flatnonzero(allowed & np.isfinite(values) & (values >= 12))
    used_sectors = {item['sid'] for item in pins}
    used_codes = {item['lead_code'] for item in pins}
    automatic = []
    structure_order = candidates[np.argsort(-catch_sec[candidates], kind='stable')]
    tiers = d.get('stock_tier')
    early = (tiers[slot] == 1) if tiers is not None else recent_launches(d, slot)
    active = np.isin(tiers[slot], (1, 2, 3, 6)) if tiers is not None else np.ones(len(d['codes']), dtype=bool)
    stock_ids, sector_ids = d.get('stock_ids'), d.get('sector_ids')
    stk_anom = d.get('stock_anomaly')
    def sector_order(mask):
        if stock_ids is None or sector_ids is None or not mask.any():
            return np.array([], dtype=int)
        members = mask[stock_ids]
        lead_scores = np.full(len(groups), -np.inf, dtype=np.float32)
        member_ranks = discovery_rank(d, 'stock', slot, stock_ids[members])
        if stk_anom is not None:
            member_anom = np.nan_to_num(stk_anom[slot, stock_ids[members]], nan=0.0)
            member_ranks = 0.55 * member_ranks + 0.45 * member_anom
        np.maximum.at(lead_scores, sector_ids[members], member_ranks)
        eligible = candidates[np.isfinite(lead_scores[candidates])]
        return eligible[np.argsort(-lead_scores[eligible] - 0.50 * catch_sec[eligible], kind='stable')]

    def fill(order, limit, mask, badge=None):
        for sid in order:
            if len(seats) + len(automatic) >= limit:
                return
            sid = int(sid)
            if sid in used_sectors or any(_sector_jaccard(groups, sid, it['sid']) > 0.55 for it in automatic):
                continue
            if not mask[groups[sid]].any():
                continue
            # 板块席位按对应梯队准入，但展示的重点个股必须取该板块真正的结构强度龙头
            lead_candidates = _structural_lead_order(d, slot, groups[sid], sid)
            if not len(lead_candidates):
                lead_candidates = _stock_order(d, slot, groups[sid][mask[groups[sid]]], sid)
            for index in lead_candidates[:3]:
                lead = _lead_at(d, slot, int(index))
                if lead[0] in used_codes or lead[-1] in ('系统保护', '融合否决'):
                    continue
                item = _catch_item(d, slot, sid, lead)
                if badge:
                    wave_t = int(d['stock_wave'][slot, index]) if d.get('stock_wave') is not None else -1
                    item.update(kind='EARLY', badge=badge, color='#fbbf24',
                                tau=wave_t if wave_t >= 0 else item['tau'])
                item['lead_open_low'] = bool(int(_metric_value(d, 'open_low_stock', slot, index, 0)) & 1)
                item['lead_anomaly'] = float(_metric_value(d, 'stock_anomaly', slot, index, 0.0))
                item['lead_anomaly_flags'] = int(_metric_value(d, 'stock_anomaly_flags', slot, index, 0))
                item['lead_vol_ratio'] = float(_metric_value(d, 'stock_vol_ratio', slot, index))
                automatic.append(item)
                used_codes.add(lead[0])
                used_sectors.add(sid)
                break

    fill(sector_order(early), len(seats) + 1, early, '起势')
    if tiers is not None:
        recovery = tiers[slot] == 2
        fill(sector_order(recovery), min(5, len(seats) + len(automatic) + 1), recovery, '承接')
    fill(structure_order, 5, active)
    result = (seats + automatic + pins[3:])[:5]
    stock_scores = d.get('stock_score')
    if (not result and SPLIT <= slot < SPLIT + 5 and stock_scores is not None
            and not np.isfinite(stock_scores[slot]).any()):
        # 午后首批报价未到：保留上午捕手作为明确标注的历史参考，
        # 不把午前信号升级为午后实时机会。
        result = compute_v3_catch_items(d, SPLIT - 1, kmask)
        for item in result:
            item.update(badge='午前参考', note='11:30参考 · ' + item['note'],
                        op_state='午前参考', reference=True)
    return result


class TideCatchStrip(QWidget):
    """悬浮可拖动/可折叠的 V3 潮汐捕手 + 缩量可观测线 + 高级标记跟踪卡。"""

    sector_clicked = pyqtSignal(int)
    stock_detail_requested = pyqtSignal(str, str)
    lead_clicked = pyqtSignal(int, str, str)
    pin_toggled = pyqtSignal(dict)
    filter_pinned_toggled = pyqtSignal(bool)
    clear_pins_requested = pyqtSignal()
    geometry_changed = pyqtSignal(int, int, bool)

    DEFAULT_W = 560
    EXPANDED_H = 176
    COLLAPSED_H = 28

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.DEFAULT_W, self.EXPANDED_H)
        self.setMouseTracking(True)
        self.items: List[dict] = []
        self.selected_sid: int = -1
        self.pinned_count: int = 0
        self.pinned_only: bool = False
        self._collapsed: bool = False
        self._row_rects: List[QRectF] = []
        self._pin_rects: List[QRectF] = []
        self._lead_rects: List[Optional[QRectF]] = []
        self._track_btn_rect: Optional[QRectF] = None
        self._clear_btn_rect: Optional[QRectF] = None
        self._collapse_btn_rect: Optional[QRectF] = None
        self._hover_row: int = -1
        self._hover_pin: int = -1
        self._hover_lead: int = -1
        self._dragging: bool = False
        self._drag_offset: Optional[QPointF] = None
        self._sig = None
        self._pm_key = None
        self._pm_cache: Optional[QPixmap] = None
        self._frame = None
        self._slot = 0
        self._replay = None
        self._reference = None

    def set_collapsed(self, collapsed: bool, emit_sig: bool = False):
        self._collapsed = bool(collapsed)
        self.setFixedSize(self.width(), self.COLLAPSED_H if self._collapsed else self.EXPANDED_H)
        self.update()
        if emit_sig:
            self.geometry_changed.emit(self.x(), self.y(), self._collapsed)

    def adapt_to_parent(self):
        par = self.parentWidget()
        if par is None:
            return
        target_w = max(220, min(self.DEFAULT_W, par.width() - 12))
        target_h = self.COLLAPSED_H if self._collapsed else self.EXPANDED_H
        if self.width() != target_w or self.height() != target_h:
            self.setFixedSize(target_w, target_h)
        self.clamp_to_parent()

    def clamp_to_parent(self):
        par = self.parentWidget()
        if par is None:
            return
        max_x = max(0, par.width() - self.width() - 6)
        max_y = max(0, par.height() - self.height() - 6)
        nx = max(6, min(self.x(), max_x)) if max_x >= 6 else 0
        ny = max(6, min(self.y(), max_y)) if max_y >= 6 else 0
        if nx != self.x() or ny != self.y():
            self.move(nx, ny)

    def set_frame(
        self,
        d: Optional[dict],
        slot: int,
        selected_sid: int,
        kmask: Optional[np.ndarray] = None,
        pinned_tracks: Optional[Dict[int, dict]] = None,
        reference_day=None,
    ):
        ref_time = _replay_reference_time(self._frame, self._slot, reference_day)
        if ref_time and self.items:
            self._reference = (reference_day, ref_time, self.items)
        elif self._reference and self._reference[0] != reference_day:
            self._reference = None
        sel_changed = self.selected_sid != int(selected_sid)
        self.selected_sid = int(selected_sid)
        self._frame, self._slot = d, int(slot)
        p_cnt = len(pinned_tracks) if pinned_tracks else 0
        self.pinned_count = p_cnt
        pin_sig = tuple(sorted(
            (int(k), int(v.get('pin_slot', -1)), str(v.get('lead_code') or ''), str(v.get('op_state') or ''))
            for k, v in (pinned_tracks or {}).items()
        ))
        mask_sig = None if kmask is None else np.asarray(kmask, dtype=np.uint8).tobytes()
        sig = (id(d), d.get('version', 0) if d else -1, int(slot), mask_sig, pin_sig, self.pinned_only)
        if sig != self._sig:
            self._sig = sig
            self.items = compute_v3_catch_items(d, int(slot), kmask, pinned_tracks=pinned_tracks, pinned_only=self.pinned_only)
            self.update()
        elif sel_changed:
            self.update()
        if self.items:
            self._reference = None
        self.setEnabled(self._reference is None)

    def set_replay(self, replay):
        if replay is not self._replay:
            self._replay = replay
            self._pm_key = None
            self.update()

    def _hit_test(self, pos: QPointF) -> Tuple[str, int]:
        if self._collapse_btn_rect is not None and self._collapse_btn_rect.contains(pos):
            return 'collapse', -1
        if self._clear_btn_rect is not None and self._clear_btn_rect.contains(pos):
            return 'clear', -1
        if self._track_btn_rect is not None and self._track_btn_rect.contains(pos):
            return 'track_only', -1
        if pos.y() <= 26.0:
            return 'header', -1
        if self._collapsed:
            return 'none', -1
        for idx, pr in enumerate(self._pin_rects):
            if pr.contains(pos):
                return 'pin', idx
        for idx, lr in enumerate(self._lead_rects):
            if lr is not None and lr.contains(pos):
                return 'lead', idx
        for idx, rr in enumerate(self._row_rects):
            if rr.contains(pos):
                return 'row', idx
        return 'none', -1

    def mouseMoveEvent(self, event):
        if self._dragging and self._drag_offset is not None:
            par = self.parentWidget()
            gpos = self.mapToParent(event.position().toPoint())
            nx = int(gpos.x() - self._drag_offset.x())
            ny = int(gpos.y() - self._drag_offset.y())
            if par is not None:
                nx = max(6, min(nx, max(6, par.width() - self.width() - 6)))
                ny = max(6, min(ny, max(6, par.height() - self.height() - 6)))
            self.move(nx, ny)
            event.accept()
            return
        kind, idx = self._hit_test(event.position())
        hr = idx if kind in ('row', 'pin', 'lead') else -1
        hp = idx if kind == 'pin' else -1
        hl = idx if kind == 'lead' else -1
        if kind == 'header':
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        elif kind != 'none':
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        if hr != self._hover_row or hp != self._hover_pin or hl != self._hover_lead:
            self._hover_row, self._hover_pin, self._hover_lead = hr, hp, hl
            tooltip = ''
            if hr >= 0 and self._frame is not None:
                item = self.items[hr]
                code = item['lead_code']
                scope = '手动追踪' if item.get('pinned') else '板块内领跑候选'
                detail = item['note'] if item.get('pinned') else f"板块结构/时序 {item['note']}"
                state = item.get('op_state', '')
                status = state if state in ('系统保护', '融合否决', '结构转弱') else (item.get('shadow_label') or '近5分钟无影子信号')
                align_parts = []
                if item.get('gradient_label'):
                    align_parts.append(item['gradient_label'])
                if item.get('resonance_badge') and item['resonance_badge'] != '—':
                    align_parts.append(f"共振:{item['resonance_badge']}")
                if item.get('days_tracked', 1) >= 2 or item.get('cum_return_pct', 0.0) != 0.0:
                    align_parts.append(f"跟踪{item.get('days_tracked', 1)}日 {item.get('cum_return_pct', 0.0):+.1f}%({item.get('profit_state', '')})")
                align_line = f"\n{' | '.join(align_parts)}" if align_parts else ''
                tooltip = f"{item['sector']} · {scope}\n{detail}\n{item['lead_name']} ({code}) · {status}{align_line}"
                if code in self._frame['codes']:
                    tooltip += '\n' + _stock_tip(self._frame, self._slot, self._frame['codes'].index(code))
            self.setToolTip(tooltip)
            self.update()

    def leaveEvent(self, event):
        if not self._dragging and (self._hover_row >= 0 or self._hover_pin >= 0 or self._hover_lead >= 0):
            self._hover_row = self._hover_pin = self._hover_lead = -1
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        kind, idx = self._hit_test(event.position())
        if kind == 'header':
            self._dragging = True
            self._drag_offset = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if kind == 'collapse':
            self.set_collapsed(not self._collapsed, emit_sig=True)
            event.accept()
            return
        if kind == 'track_only':
            self.pinned_only = not self.pinned_only
            self._sig = None
            self.filter_pinned_toggled.emit(self.pinned_only)
            event.accept()
            return
        if kind == 'clear':
            self.pinned_only = False
            self._sig = None
            self.clear_pins_requested.emit()
            event.accept()
            return
        if kind == 'pin' and 0 <= idx < len(self.items):
            self.pin_toggled.emit(dict(self.items[idx]))
            event.accept()
            return
        if kind == 'lead' and 0 <= idx < len(self.items):
            it = self.items[idx]
            if it['lead_code']:
                self.lead_clicked.emit(int(it['sid']), it['lead_code'], it['lead_name'])
                event.accept()
                return
        if kind == 'row' and 0 <= idx < len(self.items):
            self.sector_clicked.emit(self.items[idx]['sid'])
            event.accept()

    def mouseReleaseEvent(self, event):
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self._drag_offset = None
            self.clamp_to_parent()
            self.setCursor(Qt.CursorShape.SizeAllCursor)
            self.geometry_changed.emit(self.x(), self.y(), self._collapsed)
            event.accept()

    def paintEvent(self, event):
        w, h = max(1, self.width()), max(1, self.height())
        pm_key = (w, h, self._sig, id(self._reference), self.selected_sid, self._hover_row, self._hover_pin,
                  self._hover_lead, self._collapsed, self.pinned_only, self.pinned_count)
        if self._pm_cache is not None and self._pm_key == pm_key:
            qp = QPainter(self)
            qp.drawPixmap(0, 0, self._pm_cache)
            qp.end()
            return

        pm = QPixmap(w, h)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        p.setPen(QPen(QColor(46, 98, 138, 220), 1.1))
        p.setBrush(QColor(9, 19, 30, 226))
        p.drawRoundedRect(0, 0, w - 1, h - 1, 6, 6)

        # 标题拖拽栏 + 跟踪按钮 + 折叠按钮
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 34, 52, 235))
        p.drawRoundedRect(1, 1, w - 2, 24, 5, 5)

        f_hdr = p.font()
        f_hdr.setPointSize(8)
        f_hdr.setBold(True)
        p.setFont(f_hdr)
        p.setPen(QColor('#7dd3fc'))
        clock = minute_label(self._slot) if self._frame is not None else '—'
        curve_label = '连续梯度' if self._replay is not None else '当日潮汐'
        heading = (f'潮汐捕手 · {clock} · 前日参考 {self._reference[1]}' if self._reference else
                   f'潮汐捕手 · {clock} · 板块内领跑候选 · 小图:{curve_label}')
        p.drawText(8, 17, heading)

        f_btn = p.font()
        f_btn.setPointSize(7)
        f_btn.setBold(False)
        p.setFont(f_btn)
        fm_b = p.fontMetrics()

        # 右侧控制胶囊：折叠按钮 -> 清空 -> 📌追踪(N)
        self._collapse_btn_rect = QRectF(w - 24.0, 4.0, 18.0, 18.0)
        p.setPen(QPen(QColor('#2c5270'), 1))
        p.setBrush(QColor('#12283d'))
        p.drawRoundedRect(self._collapse_btn_rect, 3, 3)
        p.setPen(QColor('#bae6fd'))
        p.drawText(self._collapse_btn_rect, Qt.AlignmentFlag.AlignCenter, '▾' if self._collapsed else '▴')

        cursor_x = self._collapse_btn_rect.left() - 4.0
        if self.pinned_count > 0:
            cw = 34.0
            self._clear_btn_rect = QRectF(cursor_x - cw, 4.0, cw, 18.0)
            p.setPen(QPen(QColor('#475569'), 1))
            p.setBrush(QColor('#1e293b'))
            p.drawRoundedRect(self._clear_btn_rect, 3, 3)
            p.setPen(QColor('#cbd5e1'))
            p.drawText(self._clear_btn_rect, Qt.AlignmentFlag.AlignCenter, '清空')
            cursor_x = self._clear_btn_rect.left() - 4.0
        else:
            self._clear_btn_rect = None

        trk_txt = f'📌追踪({self.pinned_count})'
        tw_b = float(fm_b.horizontalAdvance(trk_txt)) + 10.0
        self._track_btn_rect = QRectF(cursor_x - tw_b, 4.0, tw_b, 18.0)
        p.setPen(QPen(QColor('#fbbf24' if self.pinned_only else '#2c5270'), 1))
        p.setBrush(QColor('#3b2f13' if self.pinned_only else '#12283d'))
        p.drawRoundedRect(self._track_btn_rect, 3, 3)
        p.setPen(QColor('#fde68a' if (self.pinned_only or self.pinned_count > 0) else '#94a3b8'))
        p.drawText(self._track_btn_rect, Qt.AlignmentFlag.AlignCenter, trk_txt)

        self._row_rects = []
        self._pin_rects = []
        self._lead_rects = []
        if not self._collapsed:
            items = self._reference[2] if self._reference else self.items
            if not items:
                p.setPen(QColor('#64748b'))
                msg = '暂无📌标记跟踪项，点击板块右侧📌即可加入回放跟踪' if self.pinned_only else '等待起势、承接或延续证据…'
                p.drawText(self.rect().adjusted(8, 24, -8, -4), Qt.AlignmentFlag.AlignCenter, msg)
            else:
                self._paint_rows(p, w, h, items)

        p.end()
        self._pm_key = pm_key
        self._pm_cache = pm
        qp = QPainter(self)
        qp.drawPixmap(0, 0, pm)
        qp.end()

    def _paint_rows(self, p: QPainter, w: int, h: int, items):
        y0 = 27.0
        row_h = (h - y0 - 4.0) / 5.0
        split_x = min(max(180.0, w * 0.61), max(180.0, w - 30.0))

        f_row = p.font()
        f_row.setPointSize(8)
        f_row.setBold(False)
        p.setFont(f_row)
        fm = p.fontMetrics()

        for i, it in enumerate(items[:5]):
            ry = y0 + i * row_h
            rect = QRectF(4.0, ry + 1.0, w - 8.0, row_h - 2.0)
            self._row_rects.append(rect)

            is_pin = bool(it.get('pinned'))
            is_sel = it['sid'] == self.selected_sid
            is_hov = i == self._hover_row
            bg = QColor('#153149') if is_sel else (QColor('#1c261d') if is_pin else (QColor('#112639') if is_hov else QColor('#0d1a26')))
            bd = QColor('#38bdf8') if is_sel else (QColor('#b4861e') if is_pin else (QColor('#284b68') if is_hov else QColor('#162a3c')))
            p.setPen(QPen(bd, 1.0))
            p.setBrush(bg)
            p.drawRoundedRect(rect, 3, 3)

            # 最左侧 📌 标记点击框
            pin_rect = QRectF(rect.left() + 3.0, rect.top() + 3.0, 20.0, rect.height() - 6.0)
            self._pin_rects.append(pin_rect)
            is_phov = i == self._hover_pin
            p.setPen(QPen(QColor('#fbbf24' if (is_pin or is_phov) else '#264259'), 0.9))
            p.setBrush(QColor('#3b2f13' if is_pin else ('#16324a' if is_phov else '#0f1e2c')))
            p.drawRoundedRect(pin_rect, 3, 3)
            p.setPen(QColor('#fbbf24' if is_pin else '#64748b'))
            p.drawText(pin_rect, Qt.AlignmentFlag.AlignCenter, '📌')

            # 类型胶囊徽标
            badge_w = 56.0
            b_rect = QRectF(pin_rect.right() + 3.0, rect.top() + 3.0, badge_w, rect.height() - 6.0)
            b_col = QColor(it['color'])
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(b_col.red(), b_col.green(), b_col.blue(), 42))
            p.drawRoundedRect(b_rect, 3, 3)
            p.setPen(b_col)
            p.drawText(b_rect, Qt.AlignmentFlag.AlignCenter, it['badge'])

            # 结构领跑股，点击直达个股详情。
            lead_rect: Optional[QRectF] = None
            lead_right = split_x - 4.0
            if it['lead_code']:
                op = it.get('op_state', '—')
                danger = op in ('结构转弱', '系统保护', '融合否决')
                a_flags = int(it.get('lead_anomaly_flags', 0) or 0)
                prefix = '🔊' if it.get('voice_played') else (
                    '⚡' if (it.get('lead_open_low') or a_flags & (1 | 2 | 4)) else ''
                )
                shadow_label = it.get('shadow_label')
                display_state = op if danger else (shadow_label or '候选')
                lead_txt = f"{prefix}{it['lead_name']} {display_state}"
                ltw = min(145.0, float(fm.horizontalAdvance(lead_txt)) + 10.0)
                lead_rect = QRectF(lead_right - ltw, rect.top() + 3.0, ltw, rect.height() - 6.0)
                is_lhov = i == self._hover_lead
                l_bd = '#ef4444' if danger else ('#4ade80' if shadow_label == TIDE_CONFIRMED_LABEL else '#38bdf8')
                p.setPen(QPen(QColor('#fbbf24' if is_lhov else l_bd), 0.9))
                p.setBrush(QColor('#1e3d52' if is_lhov else '#112536'))
                p.drawRoundedRect(lead_rect, 3, 3)
                p.setPen(QColor('#fca5a5' if danger else '#bae6fd'))
                p.drawText(lead_rect.adjusted(3, 0, -3, 0), Qt.AlignmentFlag.AlignCenter, fm.elidedText(lead_txt, Qt.TextElideMode.ElideRight, int(ltw - 4)))
                lead_right = lead_rect.left() - 4.0
            self._lead_rects.append(lead_rect)

            # 板块名 + 跟踪/信号注记
            note_txt = str(it['note'])
            ntw = min(112.0, float(fm.horizontalAdvance(note_txt)) + 4.0)
            name_x = b_rect.right() + 5.0
            name_max_w = max(0.0, lead_right - name_x - ntw - 2.0)
            p.setPen(QColor('#f1f5f9'))
            p.drawText(QRectF(name_x, rect.top(), name_max_w, rect.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, fm.elidedText(_sector_label(it['sector']), Qt.TextElideMode.ElideRight, int(name_max_w)))
            p.setPen(b_col)
            note_w = min(ntw, max(0.0, lead_right - name_x - 36.0))
            p.drawText(QRectF(lead_right - note_w, rect.top(), note_w, rect.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, fm.elidedText(note_txt, Qt.TextElideMode.ElideRight, int(note_w)))

            # 右半区：缩量/放量柱 + 0%=VWAP水尺虚线 + 走势折线 + 标记竖线
            gx0 = split_x + 4.0
            gx1 = rect.right() - 5.0
            gy0 = rect.top() + 3.0
            gy1 = rect.bottom() - 3.0
            gw = max(20.0, gx1 - gx0)
            gh = max(10.0, gy1 - gy0)
            if self._replay is not None and self._reference is None:
                pin = int(it.get('pin_slot', -1)) if is_pin else -1
                self._paint_replay_curve(p, int(it['sid']), QRectF(gx0, gy0, gw, gh), pin)
                continue
            curve = it['curve']
            vr_c = it['vr_curve']
            ticks_c = it['ticks']
            fin_idx = np.flatnonzero(np.isfinite(curve))
            if len(fin_idx) >= 2:
                vmax = max(1.0, float(np.nanmax(np.abs(curve[fin_idx]))))
                mid_y = gy0 + gh * 0.5
                p.setPen(QPen(QColor('#2c5270'), 0.85, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(gx0, mid_y), QPointF(gx1, mid_y))

                n_pts = len(curve)
                dx = gw / max(1, n_pts - 1)
                if vr_c is not None:
                    bw = max(2.0, min(4.5, dx * 0.72))
                    for k_i in fin_idx.tolist():
                        vrv = float(vr_c[k_i]) if np.isfinite(vr_c[k_i]) else 1.0
                        if vrv <= 0.78:
                            col_bar = QColor(34, 211, 238, 120)
                        elif vrv >= 1.35:
                            col_bar = QColor(251, 146, 60, 125)
                        else:
                            col_bar = QColor(56, 139, 253, 42)
                        bh = min(gh * 0.42, max(2.0, min(vrv, 2.2) * gh * 0.18))
                        px_b = gx0 + k_i * dx
                        p.setPen(Qt.PenStyle.NoPen)
                        p.setBrush(col_bar)
                        p.drawRect(QRectF(px_b - bw * 0.5, gy1 - bh, bw, bh))

                for pos_i in range(len(fin_idx) - 1):
                    c0, c1 = int(fin_idx[pos_i]), int(fin_idx[pos_i + 1])
                    if c1 - c0 > 4:
                        continue
                    v0, v1 = float(curve[c0]), float(curve[c1])
                    py0 = mid_y - (v0 / vmax) * (gh * 0.46)
                    py1 = mid_y - (v1 / vmax) * (gh * 0.46)
                    lc = QColor('#ff7b54') if 0.5 * (v0 + v1) >= 0.0 else QColor('#38bdf8')
                    p.setPen(QPen(lc, 1.45))
                    p.drawLine(QPointF(gx0 + c0 * dx, py0), QPointF(gx0 + c1 * dx, py1))

                if is_pin and len(ticks_c):
                    p_slot = int(it.get('pin_slot', -1))
                    pos_p = int(np.searchsorted(ticks_c, p_slot))
                    if 0 <= pos_p < n_pts:
                        px_m = gx0 + pos_p * dx
                        p.setPen(QPen(QColor(251, 191, 36, 190), 1.1, Qt.PenStyle.DotLine))
                        p.drawLine(QPointF(px_m, gy0), QPointF(px_m, gy1))

                c_end = int(fin_idx[-1])
                py_end = mid_y - (float(curve[c_end]) / vmax) * (gh * 0.46)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor('#ffffff'))
                p.drawEllipse(QPointF(gx0 + c_end * dx, py_end), 2.2, 2.2)

    def _paint_replay_curve(self, painter, sid, rect, pin):
        replay = self._replay
        matrix = replay.values[:, sid:sid + 1]
        end = replay.start + self._slot
        ticks = TidePlot._replay_ticks(matrix, end, 18)
        values = matrix[ticks, 0]
        observed = np.flatnonzero(np.isfinite(values))
        if not len(observed):
            return
        scale = max(1.0, float(np.max(np.abs(values[observed]))))
        center = rect.center().y()
        width_per_minute = rect.width() / (len(replay.timeline) * len(MINUTES) - 1)

        def point(i):
            return QPointF(rect.left() + ticks[i] * width_per_minute,
                           center - values[i] / scale * rect.height() * 0.46)

        painter.setPen(QPen(QColor('#2c5270'), 0.85, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(rect.left(), center), QPointF(rect.right(), center))
        for left, right in zip(observed[:-1], observed[1:]):
            days_apart = ticks[right] // len(MINUTES) - ticks[left] // len(MINUTES)
            if days_apart > 1:
                continue
            color = QColor('#ff7b54' if values[left] + values[right] >= 0 else '#38bdf8')
            style = Qt.PenStyle.DashLine if days_apart else Qt.PenStyle.SolidLine
            painter.setPen(QPen(color, 1.45, style))
            painter.drawLine(point(left), point(right))
        if 0 <= pin <= self._slot:
            x = rect.left() + (replay.start + pin) * width_per_minute
            painter.setPen(QPen(QColor('#fbbf24'), 1.1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor('#ffffff'))
        painter.drawEllipse(point(observed[-1]), 2.2, 2.2)


def ranked(values: np.ndarray, mask: Optional[np.ndarray] = None, top_n: int = 5) -> np.ndarray:
    if values is None:
        return np.array([], dtype=np.int32)
    if mask is not None and len(mask) == len(values):
        good = np.flatnonzero(np.isfinite(values) & mask)
    else:
        good = np.flatnonzero(np.isfinite(values))
    if not len(good):
        return good
    return good[np.argsort(-values[good], kind='stable')[:top_n]]


class FlatStockOverlayWidget(QWidget):
    """平面模式独立个股走势悬浮窗：支持拖拽位置、边缘/角点调整宽高、双击变大/还原、折叠与持久化。"""

    DEFAULT_W = 480
    DEFAULT_H = 220
    MIN_W = 280
    MIN_H = 120
    HEADER_H = 26
    COLLAPSED_H = 26
    EDGE_MARGIN = 6
    CORNER_MARGIN = 12

    geometry_changed = pyqtSignal(int, int, int, int, bool)
    stock_picked = pyqtSignal(int)
    stock_double_picked = pyqtSignal(int)
    clear_requested = pyqtSignal()

    def __init__(self, plot_owner: 'TidePlot'):
        super().__init__(plot_owner)
        self._plot = plot_owner
        self.setMouseTracking(True)
        self.resize(self.DEFAULT_W, self.DEFAULT_H)
        self._placed = False
        self._collapsed = False
        self._zoomed = False
        self._expanded_h = self.DEFAULT_H
        self._normal_rect: Optional[Tuple[int, int, int, int]] = None
        self._drag_mode: str = ''
        self._drag_start_global: Optional[QPointF] = None
        self._drag_start_geom: Optional[QRect] = None
        self._zoom_btn_rect: Optional[QRectF] = None
        self._collapse_btn_rect: Optional[QRectF] = None
        self._close_btn_rect: Optional[QRectF] = None
        self._chart_rect: Optional[QRectF] = None
        self._hover_tick_x: Optional[float] = None
        self._hover_idx: Optional[int] = None
        self._stock_hit_items: List[Tuple[int, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
        self._ebb_marker_cache: Dict[Tuple[Any, ...], Tuple[Optional[int], int, int]] = {}

    def ensure_initial_placement(self):
        if self._placed:
            return
        par = self.parentWidget()
        if par is None or par.width() <= 0 or par.height() <= 0:
            return
        w = min(self.DEFAULT_W, max(self.MIN_W, par.width() - 24))
        h = self.COLLAPSED_H if self._collapsed else min(self.DEFAULT_H, max(self.MIN_H, par.height() - 48))
        x = max(8, par.width() - w - 12)
        y = 38
        self.setGeometry(x, y, w, h)
        if not self._collapsed:
            self._expanded_h = h
        self._placed = True
        self.clamp_to_parent()

    def set_collapsed(self, collapsed: bool, emit_sig: bool = False):
        collapsed = bool(collapsed)
        if collapsed == self._collapsed:
            return
        if collapsed:
            if not self._zoomed:
                self._expanded_h = max(self.MIN_H, self.height())
            self._collapsed = True
            self.resize(self.width(), self.COLLAPSED_H)
        else:
            self._collapsed = False
            par = self.parentWidget()
            max_h = max(self.MIN_H, par.height() - 16) if par is not None else 600
            self.resize(self.width(), max(self.MIN_H, min(self._expanded_h, max_h)))
        self.clamp_to_parent()
        self.update()
        if emit_sig:
            self._emit_geometry_changed()

    def toggle_zoom_double(self):
        par = self.parentWidget()
        if par is None or par.width() <= 0 or par.height() <= 0:
            return
        if self._collapsed:
            self.set_collapsed(False, emit_sig=False)
        if not self._zoomed:
            self._normal_rect = (self.x(), self.y(), self.width(), max(self.MIN_H, self.height()))
            max_w = max(self.MIN_W, par.width() - 16)
            max_h = max(self.MIN_H, par.height() - 16)
            bw = max(self.MIN_W, min(max_w, max(int(par.width() * 0.88), self.width() + 120)))
            bh = max(self.MIN_H, min(max_h, max(int(par.height() * 0.64), self.height() + 90)))
            bx = max(8, (par.width() - bw) // 2)
            by = max(8, (par.height() - bh) // 2)
            self._zoomed = True
            self.setGeometry(bx, by, bw, bh)
        else:
            self._zoomed = False
            if self._normal_rect is not None:
                nx, ny, nw, nh = self._normal_rect
                self._expanded_h = max(self.MIN_H, nh)
                self.setGeometry(nx, ny, nw, nh)
            else:
                self.resize(self.DEFAULT_W, self.DEFAULT_H)
            self._normal_rect = None
            self.clamp_to_parent()
        self.update()

    def reset_layout(self):
        self._zoomed = False
        self._normal_rect = None
        self._collapsed = False
        self._placed = False
        self._expanded_h = self.DEFAULT_H
        self.ensure_initial_placement()
        self.update()
        self._emit_geometry_changed()

    def restore_layout(self, pos=None, size=None, collapsed: bool = False):
        self._zoomed = False
        self._normal_rect = None
        par = self.parentWidget()
        max_w = max(self.MIN_W, par.width() - 12) if par is not None and par.width() > 0 else 1600
        max_h = max(self.MIN_H, par.height() - 12) if par is not None and par.height() > 0 else 1000
        w, h = self.DEFAULT_W, self.DEFAULT_H
        if isinstance(size, (list, tuple)) and len(size) == 2:
            w = max(self.MIN_W, min(max_w, int(size[0])))
            h = max(self.MIN_H, min(max_h, int(size[1])))
        self._expanded_h = h
        self._collapsed = bool(collapsed)
        real_h = self.COLLAPSED_H if self._collapsed else h
        self.resize(w, real_h)
        if isinstance(pos, (list, tuple)) and len(pos) == 2:
            self.move(int(pos[0]), int(pos[1]))
            self._placed = True
        else:
            self._placed = False
            self.ensure_initial_placement()
        self.clamp_to_parent()
        self.update()

    def export_layout(self) -> Tuple[int, int, int, int, bool]:
        if self._zoomed and self._normal_rect is not None:
            nx, ny, nw, nh = self._normal_rect
            return int(nx), int(ny), int(nw), int(nh), bool(self._collapsed)
        exp_h = self._expanded_h if self._collapsed else max(self.MIN_H, self.height())
        return int(self.x()), int(self.y()), int(self.width()), int(exp_h), bool(self._collapsed)

    def _emit_geometry_changed(self):
        x, y, w, h, col = self.export_layout()
        self.geometry_changed.emit(x, y, w, h, col)

    def adapt_to_parent(self):
        if not self._placed:
            self.ensure_initial_placement()
            return
        par = self.parentWidget()
        if par is None or par.width() <= 0 or par.height() <= 0:
            return
        max_w = max(self.MIN_W, par.width() - 12)
        max_h = max(self.MIN_H, par.height() - 12)
        nw = min(self.width(), max_w)
        nh = self.COLLAPSED_H if self._collapsed else min(self.height(), max_h)
        if nw != self.width() or nh != self.height():
            self.resize(max(self.MIN_W, nw), self.COLLAPSED_H if self._collapsed else max(self.MIN_H, nh))
        self.clamp_to_parent()

    def clamp_to_parent(self):
        par = self.parentWidget()
        if par is None or par.width() <= 0 or par.height() <= 0:
            return
        max_x = max(0, par.width() - self.width() - 6)
        max_y = max(0, par.height() - self.height() - 6)
        nx = max(6, min(self.x(), max_x)) if max_x >= 6 else 0
        ny = max(6, min(self.y(), max_y)) if max_y >= 6 else 0
        if nx != self.x() or ny != self.y():
            self.move(nx, ny)

    def _edge_hit(self, pos: QPointF) -> str:
        if self._collapsed:
            w = self.width()
            if pos.x() <= self.EDGE_MARGIN:
                return 'left'
            if pos.x() >= w - self.EDGE_MARGIN:
                return 'right'
            return ''
        x, y, w, h = pos.x(), pos.y(), self.width(), self.height()
        if x >= w - self.CORNER_MARGIN and y >= h - self.CORNER_MARGIN:
            return 'bottom_right'
        if x <= self.CORNER_MARGIN and y >= h - self.CORNER_MARGIN:
            return 'bottom_left'
        if x >= w - self.CORNER_MARGIN and y <= self.CORNER_MARGIN:
            return 'top_right'
        if x <= self.CORNER_MARGIN and y <= self.CORNER_MARGIN:
            return 'top_left'
        if x <= self.EDGE_MARGIN:
            return 'left'
        if x >= w - self.EDGE_MARGIN:
            return 'right'
        if y >= h - self.EDGE_MARGIN:
            return 'bottom'
        if y <= self.EDGE_MARGIN and x < w - 90:
            return 'top'
        return ''

    @staticmethod
    def _cursor_for_edge(edge: str) -> Qt.CursorShape:
        if edge in ('left', 'right'):
            return Qt.CursorShape.SizeHorCursor
        if edge in ('top', 'bottom'):
            return Qt.CursorShape.SizeVerCursor
        if edge in ('bottom_right', 'top_left'):
            return Qt.CursorShape.SizeFDiagCursor
        if edge in ('bottom_left', 'top_right'):
            return Qt.CursorShape.SizeBDiagCursor
        return Qt.CursorShape.ArrowCursor

    def _hit_header_btn(self, pos: QPointF) -> str:
        for name, rect in (('close', self._close_btn_rect),
                           ('collapse', self._collapse_btn_rect),
                           ('zoom', self._zoom_btn_rect)):
            if rect is not None and rect.contains(pos):
                return name
        return ''

    def _nearest_stock(self, pos: QPointF) -> Optional[int]:
        best_stock, best_dist = None, 18.0
        px, py = pos.x(), pos.y()
        for stock_idx, sx, sy, valid, _vals in self._stock_hit_items:
            ok = valid & np.isfinite(sx) & np.isfinite(sy)
            if not ok.any():
                continue
            d2 = (sx[ok] - px) ** 2 + (sy[ok] - py) ** 2
            dist = float(np.sqrt(d2.min()))
            if dist <= best_dist:
                best_dist = dist
                best_stock = stock_idx
        return best_stock

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position()
        btn = self._hit_header_btn(pos)
        if btn == 'zoom':
            self.toggle_zoom_double()
            event.accept()
            return
        if btn == 'collapse':
            self.set_collapsed(not self._collapsed, emit_sig=True)
            event.accept()
            return
        if btn == 'close':
            self.clear_requested.emit()
            event.accept()
            return
        edge = self._edge_hit(pos)
        if edge:
            self._drag_mode = f'resize:{edge}'
            self._drag_start_global = event.globalPosition()
            self._drag_start_geom = QRect(self.geometry())
            event.accept()
            return
        if pos.y() <= self.HEADER_H:
            self._drag_mode = 'move'
            self._drag_start_global = event.globalPosition()
            self._drag_start_geom = QRect(self.geometry())
            event.accept()
            return
        if self._chart_rect is not None and self._chart_rect.contains(pos):
            hit_stk = self._nearest_stock(pos)
            if hit_stk is not None:
                self.stock_picked.emit(hit_stk)
        event.accept()

    def mouseMoveEvent(self, event):
        pos = event.position()
        if self._drag_mode and self._drag_start_global is not None and self._drag_start_geom is not None:
            delta = event.globalPosition() - self._drag_start_global
            dx, dy = int(round(delta.x())), int(round(delta.y()))
            par = self.parentWidget()
            pw = par.width() if par is not None else 1920
            ph = par.height() if par is not None else 1080
            g = QRect(self._drag_start_geom)
            if self._drag_mode == 'move':
                nx = max(6, min(g.x() + dx, max(6, pw - g.width() - 6)))
                ny = max(6, min(g.y() + dy, max(6, ph - g.height() - 6)))
                self.move(nx, ny)
                self._placed = True
            else:
                edge = self._drag_mode.split(':', 1)[1]
                l, t, r, b = g.left(), g.top(), g.right(), g.bottom()
                if 'left' in edge:
                    l = min(r - self.MIN_W + 1, max(6, g.left() + dx))
                if 'right' in edge:
                    r = max(l + self.MIN_W - 1, min(pw - 7, g.right() + dx))
                if 'top' in edge and not self._collapsed:
                    t = min(b - self.MIN_H + 1, max(6, g.top() + dy))
                if 'bottom' in edge and not self._collapsed:
                    b = max(t + self.MIN_H - 1, min(ph - 7, g.bottom() + dy))
                self.setGeometry(l, t, r - l + 1, b - t + 1)
                if not self._collapsed:
                    self._expanded_h = self.height()
                self._zoomed = False
                self._normal_rect = None
                self._placed = True
            self.update()
            event.accept()
            return

        edge = self._edge_hit(pos)
        if edge:
            self.setCursor(self._cursor_for_edge(edge))
            self._hover_tick_x = None
            QToolTip.hideText()
        elif pos.y() <= self.HEADER_H:
            self.setCursor(Qt.CursorShape.OpenHandCursor if not self._hit_header_btn(pos) else Qt.CursorShape.PointingHandCursor)
            self._hover_tick_x = None
            QToolTip.hideText()
        elif self._chart_rect is not None and self._chart_rect.contains(pos) and self._stock_hit_items:
            self.setCursor(Qt.CursorShape.CrossCursor)
            self._hover_tick_x = float(pos.x())
            self._show_hover_tooltip(event.globalPosition().toPoint(), pos)
            self.update()
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            if self._hover_tick_x is not None:
                self._hover_tick_x = None
                self.update()
            QToolTip.hideText()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag_mode:
            self._drag_mode = ''
            self._drag_start_global = None
            self._drag_start_geom = None
            self.clamp_to_parent()
            self._emit_geometry_changed()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        pos = event.position()
        if pos.y() <= self.HEADER_H and not self._hit_header_btn(pos):
            self.toggle_zoom_double()
            event.accept()
            return
        if self._chart_rect is not None and self._chart_rect.contains(pos):
            hit_stk = self._nearest_stock(pos)
            plot = self._plot
            if hit_stk is None and plot.data is not None:
                codes = plot.data.get('codes') or ()
                plot_pos = QPointF(pos.x() + self.x(), pos.y() + self.y())
                for stock_idx in plot.selected_stocks:
                    if 0 <= stock_idx < len(codes):
                        rect = plot._fixed_callout_rects.get(('stock', str(codes[stock_idx])))
                        if rect is not None and rect.contains(plot_pos):
                            hit_stk = stock_idx
                            break
            if hit_stk is not None:
                self.stock_double_picked.emit(hit_stk)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event):
        if self._hover_tick_x is not None:
            self._hover_tick_x = None
            self.update()
        QToolTip.hideText()
        super().leaveEvent(event)

    def _show_hover_tooltip(self, global_pt: QPoint, pos: QPointF):
        plot = self._plot
        if plot.data is None or self._chart_rect is None or not self._stock_hit_items:
            return
        d = plot.data
        codes = d.get('codes') or ()
        names = d.get('names') or ()
        lines = []
        best_label = ''
        for stock_idx, sx, sy, valid, vals in self._stock_hit_items:
            ok = np.flatnonzero(valid & np.isfinite(sx))
            if not len(ok):
                continue
            nearest = int(ok[int(np.argmin(np.abs(sx[ok] - pos.x())))])
            val = float(vals[nearest]) if np.isfinite(vals[nearest]) else float('nan')
            if not best_label:
                ticks = (plot._replay_ticks(vals[:, None], plot._plot_slot, 28)
                         if plot._day_start else np.arange(plot.slot + 1))
                if nearest < len(ticks):
                    tk = int(ticks[nearest])
                    best_label = plot._stock_replay_time(tk) if tk < plot._day_start else minute_label(tk - plot._day_start)
            name = str(names[stock_idx]) if 0 <= stock_idx < len(names) and names[stock_idx] else str(codes[stock_idx])
            v_str = f'{val:+.2f}%' if np.isfinite(val) else '—'
            lines.append(f'{name}: {v_str}')
        if lines:
            head = f'时刻 {best_label}\n' if best_label else ''
            QToolTip.showText(global_pt, head + '\n'.join(lines), self)

    def _eval_stock_ebb_markers(
        self, d: dict, plotOwner: 'TidePlot', stock: int, stock_ticks: np.ndarray
    ) -> Tuple[Optional[int], int, int]:
        """严格因果扫描当前日内拐点：返回 (首次退潮tick, 首次级别, 当前末端级别)。"""
        if d is None or not len(stock_ticks):
            return None, 0, 0
        key = (
            id(d),
            int(d.get('version', 0)),
            int(plotOwner.slot),
            int(plotOwner._plot_slot),
            int(plotOwner._day_start),
            int(stock),
        )
        cached = self._ebb_marker_cache.get(key)
        if cached is not None:
            return cached
        prices_m = d.get('prices')
        pct_m = d.get('day_pct_stock')
        vb_m = d.get('vwap_bias_stock')
        if prices_m is None or pct_m is None or vb_m is None or stock >= prices_m.shape[1]:
            return None, 0, 0
        st_m = d.get('stock_structure')
        tm_m = d.get('stock_timing')
        tr_m = d.get('stock_tier')
        ph_m = d.get('stock_phase')
        day_start = int(plotOwner._day_start)
        max_slot = min(int(plotOwner.slot), prices_m.shape[0] - 1)
        from ats.fusion.catcher_alignment import evaluate_stock_ebb

        first_tick: Optional[int] = None
        first_lvl = 0
        cur_lvl = 0
        run_peak = 0.0
        for tk in stock_ticks:
            t_int = int(tk)
            if t_int < day_start:
                continue
            ls = t_int - day_start
            if ls < 0 or ls > max_slot:
                continue
            px = float(prices_m[ls, stock])
            if not np.isfinite(px) or px <= 0.0:
                continue
            if px > run_peak:
                run_peak = px
            ipb = ((run_peak - px) / run_peak * 100.0) if (run_peak > px and run_peak > 0.0) else 0.0
            dp = float(pct_m[ls, stock])
            vb = float(vb_m[ls, stock])
            if not (np.isfinite(dp) and np.isfinite(vb)):
                continue
            st = float(st_m[ls, stock]) if st_m is not None else 50.0
            tm = float(tm_m[ls, stock]) if tm_m is not None else 50.0
            tier = int(tr_m[ls, stock]) if tr_m is not None else 0
            phase = int(ph_m[ls, stock]) if ph_m is not None else 0
            lvl, _, _ = evaluate_stock_ebb(
                day_pct=dp,
                vwap_bias=vb,
                structure=st,
                timing=tm,
                stock_tier=tier,
                stock_phase=phase,
                intraday_pullback_pct=ipb,
            )
            cur_lvl = lvl
            if first_tick is None and lvl >= 1:
                first_tick = t_int
                first_lvl = lvl
        if len(self._ebb_marker_cache) > 64:
            self._ebb_marker_cache.clear()
        res = (first_tick, first_lvl, cur_lvl)
        self._ebb_marker_cache[key] = res
        return res

    def paintEvent(self, event):
        plot = self._plot
        d = plot.data
        if d is None or not plot.selected_stocks:
            return
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = max(1, self.width()), max(1, self.height())
            rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
            p.setPen(QPen(QColor('#2d5873'), 1.2))
            p.setBrush(QColor(8, 19, 29, 236))
            p.drawRoundedRect(rect, 6, 6)

            hdr = QRectF(1.0, 1.0, w - 2.0, self.HEADER_H - 1.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(16, 40, 58, 240))
            p.drawRoundedRect(hdr, 5, 5)
            p.setPen(QPen(QColor('#1e445c'), 1.0))
            p.drawLine(QPointF(1.0, self.HEADER_H), QPointF(w - 1.0, self.HEADER_H))

            # 标题栏按钮（放大/还原、折叠、清除）
            btn_w, btn_h, gap = 22.0, 18.0, 4.0
            bx = w - 6.0 - btn_w
            by = (self.HEADER_H - btn_h) / 2.0
            self._close_btn_rect = QRectF(bx, by, btn_w, btn_h)
            bx -= (btn_w + gap)
            self._collapse_btn_rect = QRectF(bx, by, btn_w, btn_h)
            bx -= (btn_w + gap)
            self._zoom_btn_rect = QRectF(bx, by, btn_w, btn_h)

            for r_btn, txt, tip_col in (
                (self._zoom_btn_rect, '⤡' if self._zoomed else '⤢', '#8fd3f4'),
                (self._collapse_btn_rect, '▾' if self._collapsed else '▴', '#8fd3f4'),
                (self._close_btn_rect, '✕', '#fca5a5'),
            ):
                p.setPen(QPen(QColor('#2d5873'), 0.9))
                p.setBrush(QColor('#112a3d'))
                p.drawRoundedRect(r_btn, 3, 3)
                p.setPen(QColor(tip_col))
                p.drawText(r_btn, Qt.AlignmentFlag.AlignCenter, txt)

            n_stk = len(plot.selected_stocks)
            title = f'⚡ 个股走势 ({n_stk}只) · 拖动标题/边框 · 双击变大'
            title_rect = QRectF(8.0, 1.0, max(20.0, self._zoom_btn_rect.left() - 12.0), self.HEADER_H - 1.0)
            p.setPen(QColor('#d5ecfa'))
            fm = p.fontMetrics()
            p.drawText(title_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       fm.elidedText(title, Qt.TextElideMode.ElideRight, int(title_rect.width())))

            if self._collapsed or h <= self.HEADER_H + 36:
                self._chart_rect = None
                self._stock_hit_items = []
                return

            # 1. 顶部独立摘要信息区（不压住下方曲线）
            summary_top = self.HEADER_H + 4.0
            summary_rect = QRectF(8.0, summary_top, max(40.0, w - 16.0), min(56.0, max(24.0, h * 0.28)))
            plot._paint_stock_day_summary(p, summary_rect)

            entries = plot._stock_day_summary()
            codes = d.get('codes') or ()
            names = d.get('names') or ()
            indices = [i for i in plot.selected_stocks if 0 <= i < len(codes)]
            # 计算实际摘要文本占用高度，确保曲线区紧贴其下不重叠
            summary_h = 26.0
            if entries and indices:
                line_count = 1 + (1 if len(indices) == 1 else 0) + (1 if len(indices) > 2 else 0)
                summary_h = min(56.0, max(24.0, line_count * (fm.height() + 4) + 6.0))

            chart_top = summary_top + summary_h + 4.0
            chart_bottom = h - 22.0
            if chart_bottom - chart_top < 36.0:
                self._chart_rect = None
                return
            chart = QRectF(42.0, chart_top, max(40.0, w - 54.0), chart_bottom - chart_top)
            self._chart_rect = chart
            p.setPen(QPen(QColor('#214056'), 1.0))
            p.setBrush(QColor('#07121c'))
            p.drawRoundedRect(chart, 4, 4)

            stock_curves = {}
            stock_columns = {}
            for stock in plot.selected_stocks:
                columns = plot._stock_columns(stock)
                values = plot._stock_daily_pct(columns)
                if values is not None and np.isfinite(values).any():
                    stock_curves[stock] = values
                    stock_columns[stock] = columns

            finite = (np.concatenate([vals[np.isfinite(vals)] for vals in stock_curves.values()])
                      if stock_curves else np.array([]))
            low = min(0.0, float(finite.min())) if len(finite) else -1.0
            high = max(0.0, float(finite.max())) if len(finite) else 1.0
            span = max(1.0, high - low)
            low -= span * 0.06
            high += span * 0.06
            span = high - low

            def point(tick, value):
                return QPointF(
                    chart.left() + chart.width() * tick / max(1, plot._time_span),
                    chart.bottom() - 4.0 - (chart.height() - 8.0) * (float(value) - low) / span,
                )

            # 网格与左轴百分比刻度
            f_axis = p.font()
            f_axis.setPointSize(max(7, f_axis.pointSize() - 1) if f_axis.pointSize() > 0 else 8)
            p.setFont(f_axis)
            fm_axis = p.fontMetrics()
            for gv in np.linspace(low, high, 5):
                gy = chart.bottom() - 4.0 - (chart.height() - 8.0) * (float(gv) - low) / span
                p.setPen(QPen(QColor('#1c3649'), 0.8))
                p.drawLine(QPointF(chart.left(), gy), QPointF(chart.right(), gy))
                p.setPen(QColor('#7ea3b8'))
                p.drawText(QRectF(2.0, gy - 9.0, chart.left() - 6.0, 18.0),
                           Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f'{gv:+.1f}%')
            if low < 0.0 < high:
                zy = chart.bottom() - 4.0 - (chart.height() - 8.0) * (0.0 - low) / span
                p.setPen(QPen(QColor(56, 189, 248, 125), 1.0, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(chart.left(), zy), QPointF(chart.right(), zy))

            # 底部时间刻度
            labels = (plot._time_labels() if plot._time_span > len(MINUTES) - 1
                      else ((0, '09:30'), (60, '10:30'), (120, '11:30'), (181, '14:00'), (241, '15:00')))
            for slot_i, lbl in labels:
                tx = chart.left() + chart.width() * slot_i / max(1, plot._time_span)
                p.setPen(QColor('#7ea3b8'))
                p.drawText(QRectF(tx - 22.0, chart.bottom() + 2.0, 44.0, 16.0),
                           Qt.AlignmentFlag.AlignCenter, lbl)

            # 曲线绘制
            self._stock_hit_items = []
            endpoints = {}
            stock_cur_ebb: Dict[int, int] = {}
            p.save()
            p.setClipRect(chart.adjusted(1, 1, -1, -1))
            for stock, full_values in stock_curves.items():
                stock_ticks = (plot._replay_ticks(full_values[:, None], plot._plot_slot, 36)
                               if plot._day_start else np.arange(plot.slot + 1))
                values = full_values[stock_ticks]
                valid = np.isfinite(values)
                edges = plot._connect_edges(stock_ticks, values, valid)
                sx = chart.left() + chart.width() * stock_ticks / max(1, plot._time_span)
                sy = chart.bottom() - 4.0 - (chart.height() - 8.0) * (values - low) / span
                self._stock_hit_items.append((stock, sx, sy, valid, values))
                ebb_tick, ebb_first_lvl, cur_ebb_lvl = self._eval_stock_ebb_markers(d, plot, stock, stock_ticks)
                stock_cur_ebb[stock] = cur_ebb_lvl
                ebb_pt = None
                path, started = QPainterPath(), False
                for i, tick in enumerate(stock_ticks):
                    if not valid[i] or (i > 0 and not edges[i - 1]):
                        started = False
                    if valid[i]:
                        pt = point(tick, values[i])
                        if started:
                            path.lineTo(pt)
                        else:
                            path.moveTo(pt)
                            started = True
                        if ebb_tick is not None and int(tick) == ebb_tick:
                            ebb_pt = pt
                        endpoints[stock] = (pt, int(tick), float(values[i]))
                color_hex, pinned = plot._stock_overlay_style(stock)
                color = QColor(color_hex)
                is_focus = stock == plot.focus_stock
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(color, 2.5 if (pinned or is_focus) else 1.8))
                p.drawPath(path)
                if plot._day_start:
                    p.setPen(QPen(color, 1.1, Qt.PenStyle.DashLine))
                    for a, za, b, zb in opening_bridges(stock_ticks, values, plot._plot_slot):
                        p.drawLine(point(a, za), point(b, zb))
                if ebb_pt is not None:
                    tri = QPainterPath()
                    cx, cy = ebb_pt.x(), ebb_pt.y() - 5.0
                    tri.moveTo(cx, cy + 5.0)
                    tri.lineTo(cx - 4.5, cy - 3.5)
                    tri.lineTo(cx + 4.5, cy - 3.5)
                    tri.closeSubpath()
                    p.setPen(QPen(QColor('#ffffff'), 0.9))
                    p.setBrush(QColor('#ef4444' if ebb_first_lvl >= 2 else '#f59e0b'))
                    p.drawPath(tri)
                if stock in endpoints:
                    pt_end, _tk_end, _v_end = endpoints[stock]
                    p.setPen(QPen(QColor('#ffffff'), 1.0))
                    p.setBrush(color)
                    p.drawEllipse(pt_end, 3.5, 3.5)

            if self._hover_tick_x is not None and chart.left() <= self._hover_tick_x <= chart.right():
                p.setPen(QPen(QColor(148, 197, 224, 150), 1.0, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(self._hover_tick_x, chart.top()), QPointF(self._hover_tick_x, chart.bottom()))
            p.restore()

            # 尾端股名徽标：通过 plot._paint_fixed_callouts 统一渲染并映射坐标到 plot，保持联动与测试兼容
            items = []
            for stock in plot.selected_stocks:
                if not 0 <= stock < len(codes):
                    continue
                pt_end, _tk_end, v_end = endpoints.get(
                    stock, (QPointF(chart.center().x(), chart.center().y()), plot._plot_slot, float('nan'))
                )
                color_hex, pinned = plot._stock_overlay_style(stock)
                name = str(names[stock]) if 0 <= stock < len(names) and names[stock] else str(codes[stock])
                mark = '📌' if pinned else '⚡'
                cur_ebb = stock_cur_ebb.get(stock, 0)
                ebb_tag = ' 🔴破位' if cur_ebb >= 2 else (' 🟡退潮' if cur_ebb == 1 else '')
                items.append(dict(
                    key=('stock', str(codes[stock])),
                    x=float(min(chart.right() - 120.0, max(chart.left() + 8.0, pt_end.x()))),
                    y=float(pt_end.y()),
                    title=f'{mark}{name}{ebb_tag}',
                    value=f'{v_end:+.1f}%' if np.isfinite(v_end) else '—',
                    color=color_hex,
                    leader=(Qt.PenStyle.SolidLine if pinned else Qt.PenStyle.DotLine) if stock in endpoints else None,
                    direction=plot._callout_direction(d.get('prices'), stock),
                ))
            if items:
                prev_rects = plot._callout_rects
                plot._callout_rects = []
                try:
                    plot._paint_fixed_callouts(p, items)
                finally:
                    plot._callout_rects = prev_rects
                for it in items:
                    r_fix = plot._fixed_callout_rects.get(it['key'])
                    if r_fix is not None:
                        plot._fixed_callout_rects[it['key']] = r_fix.translated(self.x(), self.y())

            # 右下角拖拽调整大小抓手
            p.setPen(QPen(QColor('#4a7e9e'), 1.3))
            for off in (4.0, 8.0, 12.0):
                p.drawLine(QPointF(w - off, h - 2.0), QPointF(w - 2.0, h - off))
        finally:
            p.end()


class TidePlot(QWidget):
    DEFAULT_CAMERA = (-0.68, 0.44, 1.15, 0.02)
    VIEW_PRESET_SLOTS = (1, 2, 3)

    picked = pyqtSignal(int)
    stock_picked = pyqtSignal(int)
    stock_leader_picked = pyqtSignal(int)
    stock_double_picked = pyqtSignal(int)
    tide_favorite_toggled = pyqtSignal(str)
    lod_finished = pyqtSignal()
    camera_changed = pyqtSignal(float, float, float)
    view_presets_changed = pyqtSignal(dict)
    clear_stock_overlay_requested = pyqtSignal()
    stock_overlay_removed = pyqtSignal(int)
    reset_catch_pos_requested = pyqtSignal()
    double_size_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(360, 260)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setMouseTracking(True)
        self.data: Optional[dict] = None
        self.replay = None
        self.angle, self.tilt, self.zoom, self.vertical_pan = self.DEFAULT_CAMERA
        self.view_presets: Dict[str, dict] = {}
        self.slot, self.selected = 0, -1
        self.selected_stock: int = -1
        self.focus_stock: int = -1
        self.selected_stocks: List[int] = []
        self._pinned_stock_codes = set()
        self._tide_favorite_codes = set()
        self._stock_color_slots = {}
        self.highlighted_sector_ids: List[int] = []
        self.reference_sector_ids = set()
        self.filter_mode = 'all'
        self.metric_mode = 'vwap_bias'
        self.render_style = 'surface'  # 'surface' | 'wave'
        self.origin = None
        self.dragged = False
        self._interacting = False
        self._hover_info: Optional[Tuple[float, float, int]] = None
        self._hover_target = None
        self._hover_paths = []
        self.pinned_tracks: Dict[int, dict] = {}
        self._callout_rects: List[QRectF] = []
        self._stock_leader_segments: Dict[Tuple[str, str], Tuple[QPointF, QPointF]] = {}
        self._sector_callouts = []
        self._flat_tiles = []
        self.flat_sector_ids = []
        self.flat_page = 0  # 平面列表首行索引
        self._flat_nav_rects = []
        self._flat_nav_hover = False
        self._callout_leaders = []
        self._fixed_callout_slots = {}
        self._fixed_callout_rects = {}
        self._fixed_callout_day = None
        self._sector_color_slots = {}
        self.callout_offset_x = 0.0
        self.callout_offset_y = 0.0
        self.callout_scale = 1.0
        self._callout_drag = False

        self._slice_key = None
        self._slice_cache = None
        self._mesh_key = None
        self._mesh_cache = None
        self._bg_pixmap_key = None
        self._bg_pixmap: Optional[QPixmap] = None
        self._last_draw_ms: float = 0.0

        self._lod_timer = QTimer(self)
        self._lod_timer.setSingleShot(True)
        self._lod_timer.setInterval(80)
        self._lod_timer.timeout.connect(self._finish_lod_interaction)

        self.flat_stock_overlay = FlatStockOverlayWidget(self)
        self.flat_stock_overlay.hide()
        self.flat_stock_overlay.stock_picked.connect(self.stock_picked)
        self.flat_stock_overlay.stock_double_picked.connect(self.stock_double_picked)
        self.flat_stock_overlay.clear_requested.connect(self._on_flat_overlay_clear)

    def _on_flat_overlay_clear(self):
        self.set_selected_stock(-1)
        self.clear_stock_overlay_requested.emit()

    def _sync_flat_stock_overlay(self):
        show = (
            self.render_style == 'flat'
            and self.data is not None
            and bool(self.selected_stocks)
        )
        if show:
            self.flat_stock_overlay.adapt_to_parent()
            if not self.flat_stock_overlay.isVisible():
                self.flat_stock_overlay.show()
            self.flat_stock_overlay.raise_()
            self.flat_stock_overlay.repaint()
        else:
            if self.flat_stock_overlay.isVisible():
                self.flat_stock_overlay.hide()

    def show_frame(
        self,
        data,
        slot: int,
        selected: int,
        filter_mode: str = 'all',
        metric_mode: str = 'vwap_bias',
        render_style: str = 'surface',
        highlighted_sectors=None,
        *,
        replay=None,
    ):
        data_changed = data is not self.data or (
            data is not None and self.data is not None and data.get('version') != self.data.get('version')
        )
        key_changed = (
            data_changed
            or replay is not self.replay
            or self.slot != int(slot)
            or self.filter_mode != (filter_mode or 'all')
            or self.metric_mode != (metric_mode or 'vwap_bias')
        )
        style_changed = self.render_style != (render_style or 'surface')
        if style_changed:
            self._flat_nav_hover = False
        self.data = data
        self.replay = replay
        day = data.get('day') if data is not None else None
        if day != self._fixed_callout_day:
            self._fixed_callout_slots.clear()
            self._sector_color_slots.clear()
            self._fixed_callout_day = day
        self.slot = int(slot)
        if key_changed or style_changed:
            self._hover_target = None
            self._hover_info = None
            self._hover_paths = []
        selection_changed = self.selected != int(selected)
        self.selected = int(selected)
        self.filter_mode = filter_mode or 'all'
        self.metric_mode = metric_mode or 'vwap_bias'
        self.render_style = render_style or 'surface'
        if ((selection_changed or style_changed) and self.render_style == 'flat'
                and self.selected in self.flat_sector_ids):
            index = self.flat_sector_ids.index(self.selected)
            count = max(1, getattr(self, '_flat_page_size', 24))
            if index < self.flat_page:
                self.flat_page = index
            elif index >= self.flat_page + count:
                self.flat_page = index - count + 1
        if highlighted_sectors is not None:
            values = [int(raw) for raw in highlighted_sectors if int(raw) >= 0]
            if values != self.highlighted_sector_ids:
                self.highlighted_sector_ids = values
        if data_changed:
            self._slice_key = None
            self._slice_cache = None
        if key_changed or style_changed:
            self._mesh_cache = None
        self._sync_flat_stock_overlay()
        self.update()

    def begin_lod_interaction(self):
        self._interacting = True
        self._lod_timer.start()

    def _finish_lod_interaction(self):
        if self._interacting:
            self._interacting = False
            self._mesh_cache = None
            self._bg_pixmap = None
            self.update()
            self.lod_finished.emit()

    def set_pinned_tracks(self, tracks: Optional[Dict[int, dict]]):
        self.pinned_tracks = dict(tracks or {})
        self.update()

    def set_selected_stock(self, stock_idx: int):
        self.set_selected_stocks(() if int(stock_idx) < 0 else (int(stock_idx),))

    def _stock_day_summary(self):
        if self.data is None:
            return []
        codes = self.data.get('codes') or ()
        names = self.data.get('names') or ()
        matrix = self.data.get('day_pct_stock')
        result = []
        for index in self.selected_stocks:
            if not 0 <= index < len(codes):
                continue
            value = (float(matrix[self.slot, index]) if matrix is not None
                     and self.slot < matrix.shape[0] and index < matrix.shape[1] else float('nan'))
            name = str(names[index]) if index < len(names) and names[index] else str(codes[index])
            result.append((name, value))
        return result

    def _paint_stock_day_summary(self, p, rect):
        entries = self._stock_day_summary()
        if not entries or rect.width() <= 0:
            return
        p.save()
        fm = p.fontMetrics()
        codes = self.data.get('codes') or ()
        indices = [i for i in self.selected_stocks if 0 <= i < len(codes)]
        labels = []
        for (name, value), index in zip(entries, indices):
            day = f'{value:+.2f}%' if np.isfinite(value) else '—'
            bias = _metric_value(self.data, 'vwap_bias_stock', self.slot, index)
            bias_text = f'{bias:+.2f}%' if np.isfinite(bias) else '—'
            structure = _score_text(self.data, 'stock_structure', self.slot, index)
            timing = _score_text(self.data, 'stock_timing', self.slot, index)
            label = f'{name} 日{day} 距均{bias_text} 构/序{structure}/{timing}'
            if self.replay is not None and self.replay.live_overlay:
                price = _metric_value(self.data, 'prices', self.slot, index)
                if not np.isfinite(price) or price <= 0:
                    label += f" · {self.data['day']} 缺样（停牌未核验）"
            labels.append(label)
        text = ' · '.join(labels)
        detail = ''
        if len(indices) == 1:
            price, previous, average = _stock_ruler_prices(self.data, self.slot, indices[0])
            def fmt(value):
                return f'{value:.2f}' if np.isfinite(value) else '—'
            detail = f'现{fmt(price)} · 均{fmt(average)} · 昨{fmt(previous)}'
        full_text = f'{text}\n{detail}' if detail else text
        max_w = max(80, int(rect.width()) - 14)
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap
        bound = fm.boundingRect(QRect(0, 0, max_w, max(40, int(rect.height()))), flags, full_text)
        panel_w = min(rect.width(), float(bound.width() + 14))
        panel_h = min(rect.height(), float(bound.height() + 10))
        panel = QRectF(rect.left(), rect.top(), panel_w, panel_h)
        alpha = int(getattr(self, 'overlay_alpha', 135))
        p.setPen(QPen(QColor(80, 140, 180, min(255, alpha)), 0.8))
        p.setBrush(QColor(7, 16, 24, max(40, min(240, alpha))))
        p.drawRoundedRect(panel, 4, 4)
        p.setPen(QColor('#c7e7f7'))
        p.drawText(QRectF(panel.left() + 7, panel.top() + 5, panel.width() - 14, panel.height() - 10),
                   flags, full_text)
        p.restore()

    def set_selected_stocks(self, stock_indices, *, pinned_codes=None, focus_stock: Optional[int] = None):
        values = []
        for raw in (() if stock_indices is None else stock_indices):
            try:
                stock_idx = int(raw)
            except (TypeError, ValueError):
                continue
            if stock_idx >= 0 and stock_idx not in values:
                values.append(stock_idx)
        pins = self._pinned_stock_codes if pinned_codes is None else set(pinned_codes)
        if focus_stock is not None and int(focus_stock) in values:
            new_focus = int(focus_stock)
        else:
            new_focus = values[-1] if values else -1
        if values != self.selected_stocks or pins != self._pinned_stock_codes or new_focus != self.focus_stock:
            self.selected_stocks = values
            self.selected_stock = values[0] if values else -1
            self.focus_stock = new_focus
            self._pinned_stock_codes = pins
            self._hover_target = None
            self._hover_paths = []
            self._sync_flat_stock_overlay()
            self.update()

    def _assign_stock_colors(self):
        codes = self.data.get('codes') or ()
        visible = [codes[index] for index in self.selected_stocks if 0 <= index < len(codes)]
        active = self._pinned_stock_codes.union(visible)
        self._stock_color_slots = {code: slot for code, slot in self._stock_color_slots.items() if code in active}
        used = set(self._stock_color_slots.values())
        for code in visible:
            if code in self._stock_color_slots:
                continue
            slot = next(i for i in range(len(used) + 1) if i not in used)
            self._stock_color_slots[code] = slot
            used.add(slot)

    def _stock_overlay_style(self, stock_idx):
        code = self.data['codes'][stock_idx]
        slot = self._stock_color_slots[code]
        color = (STOCK_OVERLAY_COLORS[slot] if slot < len(STOCK_OVERLAY_COLORS)
                 else QColor.fromHsv((slot * 137) % 360, 170, 245).name())
        return color, code in self._pinned_stock_codes

    def remove_selected_stock(self, stock_idx: int):
        stock_idx = int(stock_idx)
        self.set_selected_stocks(k for k in self.selected_stocks if k != stock_idx)

    def toggle_selected_stock(self, stock_idx: int):
        stock_idx = int(stock_idx)
        if stock_idx in self.selected_stocks:
            self.remove_selected_stock(stock_idx)
        else:
            self.set_selected_stocks((*self.selected_stocks, stock_idx))

    def set_highlighted_sectors(self, sector_ids):
        values = []
        for raw in (() if sector_ids is None else sector_ids):
            try:
                sid = int(raw)
            except (TypeError, ValueError):
                continue
            if sid >= 0 and sid not in values:
                values.append(sid)
        if values != self.highlighted_sector_ids:
            self.highlighted_sector_ids = values
            self._hover_target = None
            self._hover_paths = []
            self._sync_flat_stock_overlay()
            self.update()

    def set_camera(self, angle: float, tilt: float, zoom: float, vertical_pan: Optional[float] = None):
        self.angle = float(angle)
        self.tilt = max(-0.95, min(0.95, float(tilt)))
        self.zoom = max(0.65, min(1.85, float(zoom)))
        if vertical_pan is not None:
            self.vertical_pan = max(-0.32, min(0.32, float(vertical_pan)))
        self._mesh_cache = None
        self._bg_pixmap = None
        self._hover_target = None
        self._hover_paths = []
        self.update()
        self.update()

    def resizeEvent(self, event):
        if event is None or event.oldSize() != event.size() or self._bg_pixmap is None:
            self._mesh_cache = None
            self._bg_pixmap = None
            self._bg_pixmap_key = None
            self._hover_target = None
            self._hover_paths = []
        super().resizeEvent(event)
        for ch in self.children():
            if hasattr(ch, 'adapt_to_parent'):
                ch.adapt_to_parent()
            elif hasattr(ch, 'clamp_to_parent'):
                ch.clamp_to_parent()
        self._sync_flat_stock_overlay()

    def _get_slice(self):
        d = self.data
        end = self._plot_slot
        lod = bool(self._interacting)
        replay_stocks = tuple(self.selected_stocks) if self._day_start else ()
        key = (id(d), d.get('version', 0), id(self.replay), end, self.filter_mode, self.metric_mode,
               self.render_style, lod, replay_stocks)
        if self._slice_key == key and self._slice_cache is not None:
            return self._slice_cache

        mat = self._plot_matrix()
        floor = {'vwap_bias': 1.5, 'tide_level': 2.0, 'lift': 1.5, 'flow': 1.0}.get(self.metric_mode, 0.8)
        kmask = _kind_mask(d, self.filter_mode)
        cur_vals = mat[end]
        current_valid = np.isfinite(cur_vals)
        if kmask is not None:
            current_valid &= kmask
        n_vis = int(np.count_nonzero(current_valid))

        # 回放截面允许短暂缺值；按当前时刻之前有过数据的板块维持地形车道，避免午后首帧只剩少数/空白。
        history_valid = np.isfinite(mat[:end + 1]).any(axis=0)
        if kmask is not None:
            history_valid &= kmask
        cand = np.flatnonzero(history_valid)

        # 尚无历史有效值（如开盘前）时，保留筛选范围以便随后数据到达后车道不跳变。
        if not len(cand):
            if kmask is not None:
                cand = np.flatnonzero(kmask)
            else:
                cand = np.arange(len(d['sectors']), dtype=np.int32)

        # 按当前截面的指标强弱分位数排序后再分桶，避免随机平均抹平市场真实的高低分化与低洼结构
        if len(cand):
            sort_vals = cur_vals[cand].astype(np.float64, copy=True)
            miss_mask = ~np.isfinite(sort_vals)
            if miss_mask.any() and end > 0:
                hist_sub = mat[:end + 1, cand[miss_mask]]
                hist_ok = np.isfinite(hist_sub)
                has_hist = hist_ok.any(axis=0)
                if has_hist.any():
                    last_row = hist_sub.shape[0] - 1 - np.argmax(hist_ok[::-1, has_hist], axis=0)
                    fallback = hist_sub[last_row, np.flatnonzero(has_hist)]
                    miss_idx = np.flatnonzero(miss_mask)
                    sort_vals[miss_idx[has_hist]] = fallback
            sort_vals = np.nan_to_num(sort_vals, nan=-1e9)
            ordered = cand[np.argsort(sort_vals, kind='stable')]
        else:
            ordered = cand
        max_t = 16 if lod else 28
        step_t = max(1, (end + max_t - 1) // max_t) if end > 0 else 1
        if self.replay is None:
            ticks = np.unique(np.r_[np.arange(0, end + 1, step_t),
                                    [x for x in (SPLIT - 1, SPLIT, end) if x <= end]]).astype(int)
        else:
            ticks = self._replay_ticks(mat, end, 8 if lod else 14)
            if self.metric_mode in ('heat', 'heat_smooth'):
                starts = np.arange(0, end + 1, len(MINUTES))
                lunch_ticks = (starts[:, None] + [SPLIT - 1, SPLIT]).ravel()
                ticks = np.union1d(ticks, lunch_ticks[lunch_ticks <= end])
        visible = mat[ticks]
        finite_vis = visible[np.isfinite(visible)]
        if len(finite_vis):
            lo = float(np.percentile(finite_vis, 0.5))
            hi = float(np.percentile(finite_vis, 99.5))
            v_min = min(float(finite_vis.min()), lo)
            v_max = max(float(finite_vis.max()), hi)
            pos_top = max(0.0, min(v_max, hi * 1.05))
            neg_bot = min(0.0, max(v_min, lo * 1.05))
            span = max(floor, pos_top - neg_bot)
            pad_bot = max(0.25, span * 0.06)
            pad_top = max(0.25, span * 0.05)
            z_min = min(-0.35, neg_bot - pad_bot) if neg_bot < 0.0 else min(-0.35, lo - pad_bot)
            z_max = max(floor * 0.6, pos_top + pad_top)
            peak = max(floor, abs(z_min), abs(z_max))
        else:
            z_min, z_max, peak = -floor * 0.5, floor, floor
        if replay_stocks:
            stock_slots = np.arange(end + 1)
            for index in replay_stocks:
                series = self._stock_overlay_series(index, stock_slots)
                if series is None:
                    continue
                finite = series[np.isfinite(series)]
                if len(finite):
                    z_min = min(z_min, float(finite.min()) - 0.25)
                    z_max = max(z_max, float(finite.max()) + 0.25)

        lane_cap = (16 if lod else 26) if self.render_style == 'surface' else (20 if lod else 34)
        sizes = d.get('sizes')
        lane_pos_by_sid: Dict[int, int] = {}
        if len(ordered) > lane_cap:
            buckets = np.array_split(ordered, lane_cap)
            lane_sids_list = []
            z_rows = []
            sub_mat = visible
            for lane_i, b in enumerate(buckets):
                for s_item in b.tolist():
                    lane_pos_by_sid[int(s_item)] = lane_i
                # 稳定锚定代表板块：优先选桶内成员规模最大或居中的板块，避免每分钟跳变
                if sizes is not None and len(sizes) > int(b[-1]):
                    rep_sid = int(b[int(np.argmax(sizes[b]))])
                else:
                    rep_sid = int(b[len(b) // 2])
                lane_sids_list.append(rep_sid)
                values = sub_mat[:, b]
                count = np.count_nonzero(~np.isnan(values), axis=1)
                total = np.nansum(values, axis=1)
                z_rows.append(np.divide(total, count, out=np.full_like(total, np.nan), where=count > 0))
            lane_sids = np.array(lane_sids_list, dtype=np.int32)
            z = np.vstack(z_rows)
        else:
            lane_sids = ordered
            for lane_i, s_item in enumerate(lane_sids.tolist()):
                lane_pos_by_sid[int(s_item)] = lane_i
            z = mat[np.ix_(ticks, lane_sids)].T  # shape: (n_lanes, n_ticks)

        valid = np.isfinite(z)
        z_raw = np.nan_to_num(z, nan=0.0)
        # 掩码感知平滑：缺失值不当作 0，也不跨午休真实跳空抹平地形。
        z_safe = z_raw.copy()
        gap_thr = max(2.2, peak * 0.65)
        lunch_jumps = np.zeros((len(lane_sids), max(0, len(ticks) - 1)), dtype=bool)
        lunch_edges = np.flatnonzero(self._lunch_edges(ticks))
        overnight = self._overnight_edges(ticks)
        for c in lunch_edges.tolist():
            pair_valid = valid[:, c] & valid[:, c + 1]
            lunch_jumps[:, c] = pair_valid & (np.abs(z[:, c + 1] - z[:, c]) > gap_thr)
        if z_safe.shape[0] >= 3 and z_safe.shape[1] >= 3:
            # 轻度单轮时间方向平滑，保留板块间真实强弱落差与低洼地形
            prior = z_safe.copy()
            breaks = lunch_jumps | overnight
            left_ok = valid[:, :-2] & valid[:, 1:-1] & ~breaks[:, :-1]
            right_ok = valid[:, 2:] & valid[:, 1:-1] & ~breaks[:, 1:]
            weights = 0.15 * left_ok + 0.70 * valid[:, 1:-1] + 0.15 * right_ok
            smooth = (
                0.15 * left_ok * prior[:, :-2]
                + 0.70 * valid[:, 1:-1] * prior[:, 1:-1]
                + 0.15 * right_ok * prior[:, 2:]
            )
            z_safe[:, 1:-1] = np.where(valid[:, 1:-1], smooth / np.maximum(weights, 1e-9), 0.0)

        top5 = ranked(cur_vals, kmask, top_n=5).tolist()
        # 寻找最深低洼与最快增速标牌点
        finite_cand = cand[np.isfinite(cur_vals[cand])]
        trough_id = int(finite_cand[int(np.argmin(cur_vals[finite_cand]))]) if len(finite_cand) else -1
        accel_mat = d.get('accel')
        fast_id = -1
        if accel_mat is not None and len(finite_cand):
            av = accel_mat[self.slot, finite_cand]
            if np.isfinite(av).any():
                fast_id = int(finite_cand[int(np.nanargmax(av))])

        self._slice_key = key
        self._slice_cache = (ticks, lane_sids, z, z_safe, valid, peak, top5, trough_id, fast_id, n_vis, z_min, z_max, lane_pos_by_sid)
        return self._slice_cache

    @property
    def _day_start(self):
        return self.replay.start if self.replay is not None else 0

    @property
    def _plot_slot(self):
        return self._day_start + self.slot

    @property
    def _time_span(self):
        days = len(self.replay.timeline) if self.replay else 1
        return days * len(MINUTES) - 1

    def _plot_matrix(self):
        if self.replay is not None:
            return self.replay.values
        return _metric_matrix(self.data, self.metric_mode, self.slot)[0]

    def _time_labels(self):
        if self._time_span > len(MINUTES) - 1:
            days = self.replay.timeline
            indices = np.linspace(0, len(days) - 1, min(len(days), 5), dtype=int)
            return [(i * len(MINUTES) + len(MINUTES) // 2, days[i][5:]) for i in indices]
        return ((0, '09:30'), (60, '10:30'), (120, '午休'), (181, '14:00'), (241, '15:00'))

    @staticmethod
    def _replay_ticks(matrix, end, per_day):
        n = len(MINUTES)
        observed = np.isfinite(matrix[:end + 1]).any(axis=1)
        ticks = [np.array([end])]
        for start in range(0, end + 1, n):
            if start:
                ticks.append(np.array([start]))
            opening = np.flatnonzero(observed[start:start + REPLAY_OPENING_MINUTES]) + start
            if len(opening):
                ticks.append(opening[[0, -1]])
            for left, right in ((start, start + SPLIT), (start + SPLIT, start + n)):
                slots = np.flatnonzero(observed[left:right]) + left
                if len(slots):
                    indices = np.linspace(0, len(slots) - 1, min(len(slots), per_day // 2), dtype=int)
                    ticks.append(slots[indices])
        return np.unique(np.concatenate(ticks))

    @staticmethod
    def _overnight_edges(ticks):
        days = ticks // len(MINUTES)
        return days[:-1] != days[1:]

    @classmethod
    def _lunch_edges(cls, ticks):
        slots = ticks % len(MINUTES)
        return (slots[:-1] < SPLIT) & (slots[1:] >= SPLIT) & ~cls._overnight_edges(ticks)

    @staticmethod
    def _lunch_gap_pair(ticks: np.ndarray, valid: np.ndarray):
        morning = np.flatnonzero(valid & (ticks < SPLIT))
        afternoon = np.flatnonzero(valid & (ticks >= SPLIT))
        if not len(morning) or not len(afternoon):
            return None
        left, right = int(morning[-1]), int(afternoon[0])
        return (left, right) if right - left > 1 else None

    @classmethod
    def _connect_edges(
        cls,
        ticks: np.ndarray,
        vals: np.ndarray,
        valid_cols: Optional[np.ndarray] = None,
        gap_thr: float = 2.5,
    ) -> np.ndarray:
        """判断相邻时间点是否连线：午休前后默认连续连接，仅当真实大幅跳空时才断开。"""
        if len(ticks) < 2:
            return np.array([], dtype=bool)
        conn = ~cls._overnight_edges(ticks)
        cross = np.flatnonzero(cls._lunch_edges(ticks))
        for c in cross.tolist():
            if valid_cols is not None and not (valid_cols[c] and valid_cols[c + 1]):
                continue
            v0, v1 = vals[c], vals[c + 1]
            if np.isfinite(v0) and np.isfinite(v1) and abs(float(v1) - float(v0)) > gap_thr:
                conn[c] = False
        return conn

    @classmethod
    def _lunch_jump_edges(cls, ticks: np.ndarray, vals: np.ndarray, valid: np.ndarray, gap_thr: float) -> np.ndarray:
        jumps = np.zeros((vals.shape[0], max(0, len(ticks) - 1)), dtype=bool)
        cross = np.flatnonzero(cls._lunch_edges(ticks))
        for c in cross.tolist():
            ok = valid[:, c] & valid[:, c + 1]
            jumps[:, c] = ok & np.isfinite(vals[:, c]) & np.isfinite(vals[:, c + 1]) & (
                np.abs(vals[:, c + 1] - vals[:, c]) > gap_thr
            )
        return jumps

    def _project_fn(self, w: int, h: int, z_min: float, z_max: Optional[float] = None):
        if z_max is None:
            z_max = float(z_min)
            z_min = -z_max
        z_mid = 0.5 * (float(z_min) + float(z_max))
        z_half = max(0.5, 0.5 * (float(z_max) - float(z_min)))
        a, b = math.cos(self.angle), math.sin(self.angle)
        denom = abs(a) + abs(b) * 0.65
        z_scale = self.zoom
        tilt = self.tilt

        def project(t_norm, l_norm, val):
            x = t_norm - 0.5
            y = l_norm - 0.5
            px = w * (0.49 + 0.80 * z_scale * (a * x - b * y * 0.72) / denom)
            py = h * (
                0.56 + self.vertical_pan
                + 0.44 * z_scale * tilt * (b * x + a * y * 0.72)
                - 0.155 * z_scale * (val - z_mid) / z_half
            )
            depth = b * x + a * y * 0.72
            return px, py, depth

        return project

    @staticmethod
    def _fill_mesh_gap(ticks, heights, visible, bridge, start, end):
        left, za = start
        right, zb = end
        middle = slice(left + 1, right + int(not visible[right]))
        weight = (ticks[middle] - ticks[left]) / float(ticks[right] - ticks[left])
        heights[middle] = za + (zb - za) * weight
        visible[middle] = True
        bridge[middle] = True

    def _geometry(self):
        """构建 3D 地形投影网格与多边形深度排序（同时兼容点击命中测试）。"""
        d = self.data
        w, h = max(1, self.width()), max(1, self.height())
        ticks, lane_sids, z, z_safe, valid, peak, top5, trough_id, fast_id, n_vis, z_min, z_max, lane_pos_by_sid = self._get_slice()

        mesh_key = (self._slice_key, w, h, round(self.angle, 4), round(self.tilt, 4), round(self.zoom, 3), round(self.vertical_pan, 4), self.render_style)
        if self._mesh_key == mesh_key and self._mesh_cache is not None:
            return self._mesh_cache

        project = self._project_fn(w, h, z_min, z_max)
        n_lanes, n_ticks = z.shape
        t_norms = ticks.astype(np.float32) / self._time_span
        l_norms = np.linspace(0.0, 1.0, max(1, n_lanes), dtype=np.float32)

        # 仅补渲染网格：真实值、有效掩码、提示和策略输入保持不变。
        draw_z = z_safe.copy()
        draw_valid = valid.copy()
        bridge_mask = np.zeros_like(valid)
        bridge_edges = np.zeros((n_lanes, max(0, n_ticks - 1)), dtype=bool)
        if self._day_start:
            for lane, values in enumerate(z):
                for a, za, b, zb in opening_bridges(ticks, values, self._plot_slot):
                    left, right = np.searchsorted(ticks, [a, b])
                    if 0 <= left < right < n_ticks:
                        bridge_edges[lane, left:right] = True
                        self._fill_mesh_gap(ticks, draw_z[lane], draw_valid[lane], bridge_mask[lane],
                                            (left, za), (right, zb))
        if self.metric_mode in ('heat', 'heat_smooth'):
            for start in range(0, self._plot_slot + 1, len(MINUTES)):
                first, stop = np.searchsorted(ticks, [start, start + len(MINUTES)])
                local_ticks = ticks[first:stop] - start
                for lane in range(n_lanes):
                    pair = self._lunch_gap_pair(local_ticks, valid[lane, first:stop])
                    if pair is None:
                        continue
                    a, b = pair
                    if local_ticks[a] < SPLIT - 5 or local_ticks[b] > SPLIT + 10:
                        continue
                    left, right = first + a, first + b
                    self._fill_mesh_gap(ticks, draw_z[lane], draw_valid[lane], bridge_mask[lane],
                                        (left, z_safe[lane, left]), (right, z_safe[lane, right]))

        xx, yy, dd = project(t_norms[None, :], l_norms[:, None], draw_z)
        xx = np.broadcast_to(xx, z.shape)
        yy = np.broadcast_to(yy, z.shape)
        dd = np.broadcast_to(dd, z.shape)

        # 底面投影坐标 (z = z_min)，紧贴数据下沿避免底部大片空白；LOD 拖曳期间跳过以保流畅
        lod = bool(self._interacting)
        if self.render_style == 'surface' and not lod:
            bx, by, _ = project(t_norms[None, :], l_norms[:, None], np.full_like(z_safe, z_min))
            bx = np.broadcast_to(bx, z.shape)
            by = np.broadcast_to(by, z.shape)
        else:
            bx = by = None

        quad_meta = None
        if self.render_style == 'surface' and n_lanes > 1 and n_ticks > 1:
            # 向量化构建全部面片深度索引并由远到近排序 (Painter's Algorithm)
            q_depth = 0.25 * (dd[:-1, :-1] + dd[1:, :-1] + dd[1:, 1:] + dd[:-1, 1:])
            q_val = 0.25 * (draw_z[:-1, :-1] + draw_z[1:, :-1] + draw_z[1:, 1:] + draw_z[:-1, 1:])
            q_ok = draw_valid[:-1, :-1] & draw_valid[1:, :-1] & draw_valid[1:, 1:] & draw_valid[:-1, 1:]
            overnight = self._overnight_edges(ticks)
            q_ok[:, overnight] &= (bridge_edges[:-1] & bridge_edges[1:])[:, overnight]
            q_bridge = bridge_mask[:-1, :-1] | bridge_mask[1:, :-1] | bridge_mask[1:, 1:] | bridge_mask[:-1, 1:]
            q_bridge |= bridge_edges[:-1] | bridge_edges[1:]
            lunch_jumps = self._lunch_jump_edges(ticks, z, valid, gap_thr=max(2.2, peak * 0.65))
            for c in np.flatnonzero(self._lunch_edges(ticks)).tolist():
                q_ok[:, c] &= ~(lunch_jumps[:-1, c] | lunch_jumps[1:, c])
            rows, cols = np.nonzero(q_ok)
            if len(rows):
                order = np.argsort(q_depth[rows, cols], kind='stable')
                rows = rows[order]
                cols = cols[order]
                nv = np.clip((q_val[rows, cols] + peak) / (2.0 * peak), 0.0, 1.0)
                q_cidx = np.clip(np.rint(nv * 255.0), 0, 255).astype(np.int32)
                quad_meta = (rows, cols, q_cidx, bx, by, q_bridge[rows, cols])

        # 通道从远到近排序（供霓虹波浪模式使用）
        lane_order = np.argsort(dd.mean(axis=1), kind='stable') if n_lanes else np.array([], dtype=int)

        self._mesh_key = mesh_key
        self._mesh_cache = (
            xx,
            yy,
            z,
            z_safe,
            valid,
            ticks,
            lane_sids,
            project,
            peak,
            quad_meta,
            lane_order,
            top5,
            trough_id,
            fast_id,
            n_vis,
            z_min,
            z_max,
            lane_pos_by_sid,
        )
        return self._mesh_cache

    def _ensure_bg_pixmap(self, w: int, h: int, geom) -> QPixmap:
        bg_key = (w, h, self._mesh_key)
        if self._bg_pixmap is not None and self._bg_pixmap_key == bg_key:
            return self._bg_pixmap

        xx, yy, z, z_safe, valid, ticks, lane_sids, project, peak, quad_meta, lane_order, _top5, _tr, _fa, _nv, z_min, z_max, _lpos = geom
        pm = QPixmap(w, h)
        pm.fill(QColor('#071018'))
        bp = QPainter(pm)
        lod = bool(self._interacting)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing, not lod)

        def pt3(t_norm, l_norm, zval):
            px, py, _ = project(t_norm, l_norm, zval)
            return QPointF(float(px), float(py))

        # 1. 底部立体坐标基盘与刻度网格 (Z = z_min)
        bp.setPen(QPen(QColor('#1c3347'), 1))
        grid = ((*range(0, self._time_span, len(MINUTES)), self._time_span)
                if self._time_span > len(MINUTES) - 1 else (0, 60, 120, 121, 181, 241))
        for t in grid:
            tn = t / self._time_span
            bp.drawLine(pt3(tn, 0.0, z_min), pt3(tn, 1.0, z_min))
        for ln in np.linspace(0.0, 1.0, 6):
            bp.drawLine(pt3(0.0, ln, z_min), pt3(1.0, ln, z_min))
        # Z 轴标尺立柱与海平面/VWAP水尺(Z=0.0)参考框
        bp.setPen(QPen(QColor('#2c5270'), 1.2))
        bp.drawLine(pt3(0.0, 0.0, z_min), pt3(0.0, 0.0, z_max))
        bp.setPen(QPen(QColor(56, 189, 248, 130), 1.0, Qt.PenStyle.DashLine))
        p00, p10, p11, p01 = pt3(0.0, 0.0, 0.0), pt3(1.0, 0.0, 0.0), pt3(1.0, 1.0, 0.0), pt3(0.0, 1.0, 0.0)
        bp.setBrush(QColor(14, 116, 144, 24))
        bp.drawPolygon(QPolygonF((p00, p10, p11, p01)))
        bp.setBrush(Qt.BrushStyle.NoBrush)

        # 2. 渲染主地形
        n_lanes, n_ticks = xx.shape
        if self.render_style == 'surface' and quad_meta is not None:
            rows, cols, q_cidx, bx, by, q_bridge = quad_meta
            x00 = xx[rows, cols].tolist()
            y00 = yy[rows, cols].tolist()
            x10 = xx[rows + 1, cols].tolist()
            y10 = yy[rows + 1, cols].tolist()
            x11 = xx[rows + 1, cols + 1].tolist()
            y11 = yy[rows + 1, cols + 1].tolist()
            x01 = xx[rows, cols + 1].tolist()
            y01 = yy[rows, cols + 1].tolist()
            cidxs = q_cidx.tolist()

            # 2.1 底部投影热力底图（静态精确帧渲染；LOD 拖曳跳过以保流畅）
            bp.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            bp.setPen(Qt.PenStyle.NoPen)
            if bx is not None and by is not None:
                bx00 = bx[rows, cols].tolist()
                by00 = by[rows, cols].tolist()
                bx10 = bx[rows + 1, cols].tolist()
                by10 = by[rows + 1, cols].tolist()
                bx11 = bx[rows + 1, cols + 1].tolist()
                by11 = by[rows + 1, cols + 1].tolist()
                bx01 = bx[rows, cols + 1].tolist()
                by01 = by[rows, cols + 1].tolist()
                base_brushes = _BASE_BRUSHES
                for i in range(len(cidxs)):
                    bp.setBrush(QColor(100, 125, 140, 100) if q_bridge[i] else base_brushes[cidxs[i]])
                    bp.drawPolygon(
                        QPolygonF(
                            (
                                QPointF(bx00[i], by00[i]),
                                QPointF(bx10[i], by10[i]),
                                QPointF(bx11[i], by11[i]),
                                QPointF(bx01[i], by01[i]),
                            )
                        )
                    )

            # 2.2 3D 热力地形无边填充 + 批量绘制经纬网格（1 次 drawPath 替代上千次描边）
            surf_brushes = _SURFACE_BRUSHES
            for i in range(len(cidxs)):
                bp.setBrush(QColor(115, 145, 160, 155) if q_bridge[i] else surf_brushes[cidxs[i]])
                bp.drawPolygon(
                    QPolygonF(
                        (
                            QPointF(x00[i], y00[i]),
                            QPointF(x10[i], y10[i]),
                            QPointF(x11[i], y11[i]),
                            QPointF(x01[i], y01[i]),
                        )
                    )
                )

            if n_ticks > 1:
                wire_path = QPainterPath()
                xx_list = xx.tolist()
                yy_list = yy.tolist()
                val_list = valid.tolist()
                # 纬线（按板块车道沿时间方向）
                for r in range(n_lanes):
                    xr = xx_list[r]
                    yr = yy_list[r]
                    vr = val_list[r]
                    same_half = self._connect_edges(ticks, z[r], valid[r], gap_thr=max(2.2, peak * 0.65))
                    in_seg = False
                    for c in range(n_ticks):
                        if not vr[c] or (c > 0 and not same_half[c - 1]):
                            in_seg = False
                        if vr[c]:
                            if not in_seg:
                                wire_path.moveTo(xr[c], yr[c])
                                in_seg = True
                            else:
                                wire_path.lineTo(xr[c], yr[c])
                # 经线（按时间切片沿板块方向）
                if not lod:
                    step_c = max(1, n_ticks // 14)
                    for c in range(0, n_ticks, step_c):
                        in_seg = False
                        for r in range(n_lanes):
                            if val_list[r][c]:
                                if not in_seg:
                                    wire_path.moveTo(xx_list[r][c], yy_list[r][c])
                                    in_seg = True
                                else:
                                    wire_path.lineTo(xx_list[r][c], yy_list[r][c])
                            else:
                                in_seg = False
                bp.setRenderHint(QPainter.RenderHint.Antialiasing, not lod)
                bp.setBrush(Qt.BrushStyle.NoBrush)
                bp.setPen(QPen(QColor(18, 42, 62, 130), 0.75))
                bp.drawPath(wire_path)
        elif n_ticks == 1 and n_lanes >= 1:
            # 09:30 开盘首分钟仅 1 个时间列时，绘制横向截面脊线与节点，避免 3D 画布空白
            sec_path = QPainterPath()
            in_sec = False
            for r in range(n_lanes):
                if valid[r, 0]:
                    px_r, py_r = float(xx[r, 0]), float(yy[r, 0])
                    if not in_sec:
                        sec_path.moveTo(px_r, py_r)
                        in_sec = True
                    else:
                        sec_path.lineTo(px_r, py_r)
                else:
                    in_sec = False
            bp.setBrush(Qt.BrushStyle.NoBrush)
            bp.setPen(QPen(QColor(56, 189, 248, 210), 2.0))
            bp.drawPath(sec_path)
            bp.setPen(Qt.PenStyle.NoPen)
            for r in range(n_lanes):
                if valid[r, 0]:
                    nv = float(np.clip((float(z_safe[r, 0]) + peak) / max(1e-6, 2.0 * peak), 0.0, 1.0))
                    cidx = int(np.clip(round(nv * 255.0), 0, 255))
                    bp.setBrush(_SURFACE_BRUSHES[cidx].color())
                    bp.drawEllipse(QPointF(float(xx[r, 0]), float(yy[r, 0])), 2.6, 2.6)
        else:
            # 模式 B：霓虹波浪线框（柔和深海遮挡底衬 + QPainterPath 批量荧光脊线）
            xx_list = xx.tolist()
            yy_list = yy.tolist()
            val_list = valid.tolist()
            n_ls = max(1, len(lane_sids) - 1)
            t0_n = float(ticks[0]) / self._time_span if n_ticks else 0.0
            t1_n = float(ticks[-1]) / self._time_span if n_ticks else 1.0
            base_brush = QBrush(QColor(7, 18, 28, 130))
            for r in lane_order.tolist():
                xr = xx_list[r]
                yr = yy_list[r]
                vr = val_list[r]
                same_half = self._connect_edges(ticks, z[r], valid[r], gap_thr=max(2.2, peak * 0.65))
                if n_ticks > 1 and not self._day_start:
                    poly_pts = [QPointF(xr[c], yr[c]) for c in range(n_ticks)]
                    _, by_end, _ = project(t1_n, float(r) / n_ls, z_min)
                    _, by_beg, _ = project(t0_n, float(r) / n_ls, z_min)
                    poly_pts.append(QPointF(xr[-1], float(by_end)))
                    poly_pts.append(QPointF(xr[0], float(by_beg)))
                    bp.setPen(Qt.PenStyle.NoPen)
                    bp.setBrush(base_brush)
                    bp.drawPolygon(QPolygonF(poly_pts))

                peak_v = float(np.nanmax(z_safe[r])) if n_ticks else 0.0
                nv = max(0.0, min(1.0, (peak_v + peak) / (2.0 * peak)))
                if nv >= 0.68:
                    col = _thermal_color(nv, alpha=245)
                elif nv >= 0.45:
                    col = QColor(34, 211, 238, 230)
                else:
                    col = QColor(56, 139, 253, 195)
                ridge_path = QPainterPath()
                in_seg = False
                for c in range(n_ticks):
                    if not vr[c] or (c > 0 and not same_half[c - 1]):
                        in_seg = False
                    if vr[c]:
                        if not in_seg:
                            ridge_path.moveTo(xr[c], yr[c])
                            in_seg = True
                        else:
                            ridge_path.lineTo(xr[c], yr[c])
                bp.setBrush(Qt.BrushStyle.NoBrush)
                bp.setPen(QPen(col, 1.75))
                bp.drawPath(ridge_path)

        if self._day_start:
            bp.setPen(QPen(QColor(138, 191, 213, 165), 1.3, Qt.PenStyle.DashLine))
            for lane, values in enumerate(z):
                lane_norm = lane / max(1, len(lane_sids) - 1)
                for a, za, b, zb in opening_bridges(ticks, values, self._plot_slot):
                    bp.drawLine(pt3(a / self._time_span, lane_norm, za), pt3(b / self._time_span, lane_norm, zb))

        # 3. 坐标刻度标注
        bp.setPen(QColor('#8bb4cc'))
        f_axis = bp.font()
        f_axis.setPointSize(8)
        bp.setFont(f_axis)
        for t, lbl in self._time_labels():
            q = pt3(t / self._time_span, 1.0, z_min)
            bp.drawText(q + QPointF(-15, 16), lbl)
        z_ticks = [(z_max, f'{z_max:+.1f}'), (z_min, f'{z_min:+.1f}')]
        if z_min < -0.25 and z_max > 0.25:
            zero_lbl = '0.0(尺)' if self.metric_mode == 'vwap_bias' else ('0.0(昨收)' if self.metric_mode == 'tide_level' else '0.0')
            z_ticks.insert(1, (0.0, zero_lbl))
        for zv, lbl in z_ticks:
            q = pt3(0.0, 0.0, zv)
            bp.drawText(q + QPointF(-36, 4), lbl)

        bp.end()
        self._bg_pixmap_key = bg_key
        self._bg_pixmap = pm
        return pm

    def _draw_callout(self, p: QPainter, x: float, y: float, text: str, border_color: str, fill_alpha: int = 210, sector_id=None, draw_leader=False):
        metrics = p.fontMetrics()
        max_w = max(40.0, float(self.width() - 76))
        tw = min(max_w, float(metrics.horizontalAdvance(text)) + 14.0)
        th = metrics.height() + 6
        bounds = QRectF(8.0, 42.0, max(30.0, self.width() - 76.0), max(30.0, self.height() - 96.0))
        candidates = (
            (x - tw * 0.5, y - th - 14.0),
            (x - tw - 12.0, y - th * 0.5),
            (x + 12.0, y - th * 0.5),
            (x - tw * 0.5, y + 12.0),
            (x - tw * 0.5, y - 2.0 * (th + 8.0)),
            (x - tw * 0.5, y + th + 14.0),
        )
        placed = None
        best_cost = None
        for order, (rx0, ry0) in enumerate(candidates):
            rx = max(bounds.left(), min(bounds.right() - tw, rx0))
            ry = max(bounds.top(), min(bounds.bottom() - th, ry0))
            rect = QRectF(rx, ry, tw, th)
            overlap = 0.0
            for occupied in self._callout_rects:
                if rect.intersects(occupied):
                    crossing = rect.intersected(occupied)
                    overlap += crossing.width() * crossing.height()
            cost = (overlap, abs(rect.center().x() - x) + abs(rect.center().y() - y), order)
            if best_cost is None or cost < best_cost:
                placed, best_cost = rect, cost
            if overlap == 0.0:
                placed = rect
                break
        if placed is None:
            return
        rx, ry = placed.x(), placed.y()
        self._callout_rects.append(placed)
        if sector_id is not None:
            self._sector_callouts.append((QRectF(placed), int(sector_id)))
        edge = QPointF(min(max(x, rx), rx + tw), min(max(y, ry), ry + th))
        p.setPen(QPen(QColor(border_color), 1.2))
        if draw_leader:
            p.drawLine(QPointF(x, y), edge)
            self._callout_leaders.append(sector_id)
        p.setBrush(QColor(10, 22, 34, fill_alpha))
        p.drawRoundedRect(placed, 4, 4)
        p.setPen(QColor('#f1f5f9'))
        label = metrics.elidedText(str(text), Qt.TextElideMode.ElideRight, max(20, int(tw - 14)))
        p.drawText(placed.adjusted(7, 0, -7, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)
        return placed

    def _callout_direction(self, matrix, index, *, slot=None):
        """比较当前和前一分钟的有效值；缺失或持平时不显示方向。"""
        slot = self.slot if slot is None else slot
        if matrix is None or not (0 < slot < matrix.shape[0] and 0 <= index < matrix.shape[1]):
            return 0
        current, previous = float(matrix[slot, index]), float(matrix[slot - 1, index])
        if not (np.isfinite(current) and np.isfinite(previous)):
            return 0
        delta = current - previous
        return 1 if delta > 1e-8 else (-1 if delta < -1e-8 else 0)

    def _paint_stock_leader(self, p, item, rect):
        style = item.get('leader')
        if style is None:
            return
        x, y = item['x'], item['y']
        edge = QPointF(min(max(x, rect.left()), rect.right()), min(max(y, rect.top()), rect.bottom()))
        key = item.get('key')
        if key is not None:
            self._stock_leader_segments[key] = (QPointF(x, y), QPointF(edge))
        p.save()
        p.setPen(QPen(QColor(item['color']), 1.5, style))
        p.drawLine(QPointF(x, y), edge)
        p.restore()
        self._callout_leaders.append(item['key'])

    def _paint_fixed_callouts(self, p, items):
        """按对象分配固定行，行情变化只更新文字和引线。"""
        self._stock_leader_segments = {}
        p.save()
        font = p.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * self.callout_scale)
        p.setFont(font)
        keys = {item['key'] for item in items}
        self._fixed_callout_slots = {k: v for k, v in self._fixed_callout_slots.items() if k in keys}
        metrics = p.fontMetrics()
        row_h = metrics.height() + 9
        occupied_bottom = max((r.bottom() for r in self._callout_rects), default=42.0)
        top = max(42.0, occupied_bottom + 8.0)
        bottom = max(top + row_h, float(self.height() - 42))
        rows = max(1, int((bottom - top) // row_h))
        col_w = min(250.0 * self.callout_scale, max(150.0, (self.width() - 88.0) / 2.0))
        columns = max(1, int((self.width() - 76.0) // (col_w + 6.0)))
        capacity = rows * columns
        self._fixed_callout_slots = {k: v for k, v in self._fixed_callout_slots.items() if v < capacity}
        self._fixed_callout_rects = {}
        used = set(self._fixed_callout_slots.values())
        for item in items:
            key = item['key']
            if key not in self._fixed_callout_slots:
                slot = next((i for i in range(capacity) if i not in used), None)
                if slot is not None:
                    self._fixed_callout_slots[key] = slot
                    used.add(slot)
        positions = [v for v in self._fixed_callout_slots.values() if v < capacity]
        if positions:
            left = min(self.width() - 64.0 - col_w - (v // rows) * (col_w + 6.0) for v in positions)
            right = max(self.width() - 64.0 - (v // rows) * (col_w + 6.0) for v in positions)
            upper = min(top + (v % rows) * row_h for v in positions)
            lower = max(top + (v % rows) * row_h + row_h - 3.0 for v in positions)
            dx = max(-left, min(self.width() - right, self.callout_offset_x * self.width()))
            dy = max(-upper, min(self.height() - lower, self.callout_offset_y * self.height()))
        else:
            dx = dy = 0.0
        for item in items:
            pos = self._fixed_callout_slots.get(item['key'])
            if pos is None or pos >= capacity:
                sid = item.get('sid')
                rect = self._draw_callout(p, item['x'], item['y'], item['title'] + ' ' + item['value'], item['color'], sector_id=sid,
                                          draw_leader=self.render_style != 'flat' and sid is not None and sid == self.selected)
                if rect is not None:
                    self._fixed_callout_rects[item['key']] = QRectF(rect)
                    self._paint_stock_leader(p, item, rect)
                continue
            col, row = divmod(pos, rows)
            rx = self.width() - 64.0 - col_w - col * (col_w + 6.0) + dx
            ry = top + row * row_h + dy
            rect = QRectF(rx, ry, col_w, row_h - 3.0)
            self._fixed_callout_rects[item['key']] = QRectF(rect)
            self._callout_rects.append(rect)
            if item.get('sid') is not None:
                self._sector_callouts.append((QRectF(rect), int(item['sid'])))
            x, y = item['x'], item['y']
            edge = QPointF(min(max(x, rect.left()), rect.right()), min(max(y, rect.top()), rect.bottom()))
            p.setPen(QPen(QColor(item['color']), 1.2))
            sid = item.get('sid')
            if self.render_style != 'flat' and sid is not None and sid == self.selected:
                p.drawLine(QPointF(x, y), edge)
                self._callout_leaders.append(sid)
            self._paint_stock_leader(p, item, rect)
            p.setBrush(QColor(10, 22, 34, 230))
            p.drawRoundedRect(rect, 4, 4)
            direction = item['direction']
            arrow = '▲' if direction > 0 else ('▼' if direction < 0 else '—')
            arrow_w = metrics.horizontalAdvance(arrow) + 5
            arrow_rect = QRectF(rect.right() - arrow_w - 5, rect.top(), arrow_w, rect.height())
            p.setPen(QColor('#ff5e57' if direction > 0 else ('#2ecc71' if direction < 0 else '#91a4b7')))
            p.drawText(arrow_rect, Qt.AlignmentFlag.AlignCenter, arrow)
            value = item['value']
            title_required = float(metrics.horizontalAdvance(item['title']) + 12)
            if item.get('sid') is not None and self.metric_mode in ('heat', 'heat_smooth'):
                title_required = min(title_required, 55.0)
            value_w = min(max(20.0, arrow_rect.left() - rect.left() - title_required),
                          float(metrics.horizontalAdvance(value) + 7))
            value_rect = QRectF(arrow_rect.left() - value_w, rect.top(), value_w, rect.height())
            p.setPen(QColor('#f1f5f9'))
            value = metrics.elidedText(value, Qt.TextElideMode.ElideRight, max(1, int(value_w)))
            p.drawText(value_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, value)
            title_width = max(0, int(value_rect.left() - rect.left() - 12))
            title = metrics.elidedText(item['title'], Qt.TextElideMode.ElideRight, title_width)
            p.drawText(QRectF(rect.left() + 6, rect.top(), title_width, rect.height()),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
        p.restore()

    def _stock_columns(self, stock_idx):
        codes = (self.data.get('codes') or ()) if self.data is not None else ()
        if not 0 <= stock_idx < len(codes):
            return {}
        current = {}
        for key in STOCK_TRACK_KEYS:
            matrix = self.data.get(key)
            if matrix is not None and stock_idx < matrix.shape[1]:
                current[key] = matrix[:self.slot + 1, stock_idx]
        if not self._day_start:
            return current
        return self.replay.stock_columns(codes[stock_idx], current, self.slot)

    def _stock_daily_pct(self, columns):
        values = columns.get('day_pct_stock')
        return chain_stock_series(values, values, 'day_pct') if self._day_start else values

    def _stock_overlay_series(self, stock_idx: int, ticks: np.ndarray, columns=None):
        columns = self._stock_columns(stock_idx) if columns is None else columns
        if not columns:
            return None
        if self.metric_mode == 'vwap_bias':
            series = columns.get('vwap_bias_stock')
            if self._day_start:
                series = chain_stock_series(series, columns.get('day_pct_stock'), 'vwap_bias')
        elif self.metric_mode == 'tide_level':
            series = self._stock_daily_pct(columns)
        elif self.metric_mode == 'lift':
            day_pct = columns.get('day_pct_stock')
            if day_pct is None:
                return None
            series = np.full_like(day_pct, np.nan)
            for start in range(0, len(day_pct), len(MINUTES)):
                part = slice(start, start + len(MINUTES))
                values = day_pct[part]
                valid = np.isfinite(values)
                low = np.minimum.accumulate(np.where(valid, values, np.inf))
                series[part] = np.where(valid, np.maximum(0.0, values - low), np.nan)
        elif self.metric_mode in ('heat_smooth', 'heat'):
            series = columns.get('strength')
        else:
            series = columns.get('cum_strength')
            if series is None or not np.isfinite(series[ticks]).any():
                series = columns.get('day_pct_stock')
        return series[ticks] if series is not None else None

    def _stock_dual_baseline(self, stock_idx: int, ticks: np.ndarray, columns=None) -> Tuple[Optional[np.ndarray], str]:
        """返回与当前主视图互补的个股第二参考基线（VWAP水平尺下为昨收基线，当日潮汐下为VWAP基线）。"""
        if self.data is None or self.metric_mode not in ('vwap_bias', 'tide_level'):
            return None, ''
        columns = self._stock_columns(stock_idx) if columns is None else columns
        vb = columns.get('vwap_bias_stock')
        dp = columns.get('day_pct_stock')
        if vb is None or dp is None:
            return None, ''
        vb = vb[ticks].astype(np.float64)
        dp = dp[ticks].astype(np.float64)
        if self.metric_mode == 'vwap_bias':
            ok = np.isfinite(vb) & np.isfinite(dp) & (1.0 + dp / 100.0 > 0.05)
            base = np.where(ok, ((1.0 + vb / 100.0) / np.maximum(1.0 + dp / 100.0, 0.05) - 1.0) * 100.0, np.nan)
            return (base if np.isfinite(base).any() else None), '昨收相对模型均价'
        ok = np.isfinite(vb) & np.isfinite(dp) & (1.0 + vb / 100.0 > 0.05)
        base = np.where(ok, ((1.0 + dp / 100.0) / np.maximum(1.0 + vb / 100.0, 0.05) - 1.0) * 100.0, np.nan)
        return (base if np.isfinite(base).any() else None), '模型均价相对昨收'

    def _stock_replay_time(self, tick):
        day, slot = divmod(int(tick), len(MINUTES))
        if tick < self._day_start:
            if self.replay.live_overlay:
                return self.replay.water_source(tick)
            return f'{self.replay.days[day][5:]} {minute_label(slot)}'
        return minute_label(slot)

    def _stock_tooltip(self, stock_idx):
        tooltip = _stock_tip(self.data, self.slot, stock_idx)
        if self.replay is None or not self.replay.live_overlay:
            return tooltip
        price = _metric_value(self.data, 'prices', self.slot, stock_idx)
        if np.isfinite(price) and price > 0:
            return f'{tooltip}\n{self.replay.water_source(self._plot_slot)}'
        values = self._stock_columns(stock_idx).get('day_pct_stock')
        historical = np.flatnonzero(np.isfinite(values[:self._day_start])) if values is not None else ()
        source = self.replay.water_source(int(historical[-1])) if len(historical) else '历史分钟缓存未覆盖'
        return f"{tooltip}\n{self.data['day']} · 该分钟缺样，停牌未核验\n来源：{source}"

    def _paint_flat(self, p):
        """与 3D 共享截面的板块时序图，红涨绿跌。"""
        d, t = self.data, self.slot
        p.fillRect(self.rect(), QColor('#071018'))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._flat_tiles, self._sector_callouts = [], []
        self._callout_rects = [QRectF(child.geometry()) for child in self.children()
                               if isinstance(child, QWidget) and child.isVisible()
                               and child is not self.flat_stock_overlay]
        occupied = max((rect.bottom() for rect in self._callout_rects), default=10.0)
        base_top = min(max(40.0, occupied + 35.0), max(40.0, self.height() - 180.0))
        top = base_top
        mat, _ = _metric_matrix(d, self.metric_mode, t)
        metric_names = {'vwap_bias': 'VWAP水尺偏离 (%)', 'tide_level': '当日潮汐 (%)', 'day_pct': '成分均涨 (%)',
                        'lift': '低洼弹升 (%)', 'heat_smooth': '5分钟动能 (pp)',
                        'heat': '5分钟动能 (pp)', 'cum_heat': '累计超额 (pp)',
                        'flow': '量价方向强度（代理）'}
        actual_mode = next((key for key in metric_names if mat is not None and mat is d.get(key)), '')
        metric_name = metric_names.get(actual_mode, '板块指标缺失')
        if self.metric_mode == 'vwap_bias' and not np.isfinite(mat[t]).any():
            metric_name += ' · 当前水尺缺失'
        if actual_mode and actual_mode != self.metric_mode:
            metric_name += ' · 回退指标'
        if self.replay is not None:
            tag = '历史水位' if self.replay.live_overlay else '连续梯度'
            metric_name = f'{tag} · {metric_names[self.metric_mode]}'
            mat = self.replay.values
        note = ' · 午前参考' if self.reference_sector_ids else ''
        explanation = ' · 午休缺样虚线 · 5m非涨幅' if self.metric_mode in ('heat', 'heat_smooth') else ''
        header = f'{metric_name} · 红涨绿跌 · 非主力净流入 · 滚轮缩放{explanation}{note}'
        p.setPen(QColor('#9cc0d6'))
        p.drawText(QRectF(12, max(8.0, base_top - 28), self.width() - 24, 22),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   p.fontMetrics().elidedText(header, Qt.TextElideMode.ElideRight, max(1, self.width() - 24)))

        font = p.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * self.callout_scale)
        p.setFont(font)
        fm = p.fontMetrics()
        row_h = max(16, fm.height() + 3)
        bottom = max(top + row_h, self.height() - 39.0)
        chart_height = max(1.0, bottom - top)
        capacity = max(1, int(chart_height // row_h))
        self._flat_page_size = capacity
        ids = self.flat_sector_ids
        self.flat_page = max(0, min(self.flat_page, max(0, len(ids) - capacity)))
        visible = ids[self.flat_page:self.flat_page + capacity]
        label_w = min(250.0 * self.callout_scale, max(125.0, self.width() * 0.38))
        label_x = self.width() - label_w - 10.0
        nav_y = max(0.0, top - 27.0)
        nav_w = label_w / 4.0
        self._flat_nav_rects = [(name, QRectF(label_x + i * nav_w, nav_y, nav_w - 2, 23))
                                for i, name in enumerate(('顶部', '上翻', '下翻', '底部'))]
        if self._flat_nav_hover:
            for name, rect in self._flat_nav_rects:
                p.setPen(QPen(QColor('#387395'), 1))
                p.setBrush(QColor('#102738'))
                p.drawRoundedRect(rect, 3, 3)
                p.setPen(QColor('#d5eaf5'))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, name)
        left, right = 49.0, max(60.0, label_x - 16.0)
        graph_w = max(1.0, right - left)
        ticks = np.arange(self._plot_slot + 1) if self.replay is None else self._replay_ticks(mat, self._plot_slot, 30)
        series_by_sid = {}
        for sid in visible:
            if not 0 <= sid < len(d['sectors']):
                continue
            values = np.asarray(mat[ticks, sid], dtype=np.float64) if mat is not None else np.full(len(ticks), np.nan)
            if sid in self.reference_sector_ids:
                values[ticks >= self._day_start + SPLIT] = np.nan
            series_by_sid[sid] = values
        finite_parts = [v[np.isfinite(v)] for v in series_by_sid.values() if np.isfinite(v).any()]
        if finite_parts:
            finite = np.concatenate(finite_parts)
            low, high = min(0.0, float(finite.min())), max(0.0, float(finite.max()))
        else:
            low, high = -1.0, 1.0
        span = max(0.5, high - low)
        low, high = low - span * 0.05, high + span * 0.05
        center = (low + high) / 2.0
        half = (high - low) / (2.0 * self.zoom)
        low, high = center - half, center + half
        span = high - low

        def project(index, value):
            return QPointF(left + graph_w * index / self._time_span,
                           bottom - chart_height * (float(value) - low) / span)

        for value in np.linspace(low, high, 5):
            point = project(0, value)
            p.setPen(QPen(QColor('#233f52'), 0.8))
            p.drawLine(QPointF(left, point.y()), QPointF(right, point.y()))
            p.setPen(QColor('#86a8bb'))
            p.drawText(QRectF(0, point.y() - row_h / 2, left - 4, row_h),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f'{value:+.1f}')
        labels = self._time_labels() if self._time_span > len(MINUTES) - 1 else ((0, '09:30'), (60, '10:30'), (120, '11:30'), (181, '14:00'), (241, '15:00'))
        for slot_i, label in labels:
            x = left + graph_w * slot_i / self._time_span
            p.setPen(QColor('#86a8bb'))
            p.drawText(QRectF(x - 23, bottom + 3, 46, 19), Qt.AlignmentFlag.AlignCenter, label)

        highlighted_sids = [
            int(sid) for sid in self.highlighted_sector_ids
            if 0 <= int(sid) < len(d['sectors']) and int(sid) != self.selected
        ]
        highlight_color_by_sid = {
            sid: QColor(FLAT_HIGHLIGHT_COLORS[idx % len(FLAT_HIGHLIGHT_COLORS)])
            for idx, sid in enumerate(highlighted_sids)
        }
        has_focus = (
            (0 <= self.selected < len(d['sectors']) and self.selected in series_by_sid)
            or any(sid in series_by_sid for sid in highlight_color_by_sid)
        )
        draw_items = []
        for row, sid in enumerate(visible):
            if sid not in series_by_sid:
                continue
            rect = QRectF(label_x, top + row * row_h, label_w, row_h - 2)
            self._flat_tiles.append((rect, sid))
            tier = 2 if sid == self.selected else (1 if sid in highlight_color_by_sid else 0)
            draw_items.append((tier, row, sid, rect))
        # 普通板块先绘、捕手高亮次之、当前点选置顶，确保选中曲线不被同色线淹没且悬停优先命中
        draw_items.sort(key=lambda item: (item[0], item[1]))

        bold_font = QFont(font)
        bold_font.setBold(True)
        for tier, row, sid, rect in draw_items:
            values = series_by_sid[sid]
            valid = np.isfinite(values)
            change = _metric_value(d, 'day_pct', t, sid)
            base_color = QColor('#8a9ca8' if not np.isfinite(change) else
                                '#ff665e' if change > 0 else '#32cf86' if change < 0 else '#a8bac5')
            if tier == 2:
                color = QColor(FLAT_SELECTED_COLOR)
                curve_color = QColor(color)
                line_w = 2.6
                leader_pen = QPen(color, 1.3)
                dot_r = 4.0
                tile_bg = QColor('#26210c')
                tile_border = QPen(color, 1.8)
                text_color = QColor('#fde047')
            elif tier == 1:
                color = QColor(highlight_color_by_sid[sid])
                curve_color = QColor(color)
                line_w = 1.8
                leader_pen = QPen(color, 1.0)
                dot_r = 3.2
                tile_bg = QColor('#13283a')
                tile_border = QPen(color, 1.3)
                text_color = QColor(color)
            else:
                color = base_color
                dot_r = 2.7
                if has_focus:
                    curve_color = QColor(base_color)
                    curve_color.setAlpha(100)
                    line_w = 1.0
                    leader_pen = QPen(QColor(base_color.red(), base_color.green(), base_color.blue(), 95), 0.7)
                    tile_bg = QColor('#10202e')
                    tile_border = QPen(QColor(base_color.red(), base_color.green(), base_color.blue(), 110), 0.7)
                    text_color = QColor(base_color.red(), base_color.green(), base_color.blue(), 210)
                else:
                    curve_color = QColor(base_color)
                    line_w = 1.1
                    leader_pen = QPen(base_color, 0.7)
                    tile_bg = QColor('#10202e')
                    tile_border = QPen(base_color, 0.8)
                    text_color = QColor(base_color)

            edges = self._connect_edges(ticks, values, valid)
            screen_x = left + graph_w * ticks / self._time_span
            screen_y = bottom - chart_height * (values - low) / span
            self._cache_hover_path('sector', sid, _sector_label(d['sectors'][sid]), color.name(),
                                   screen_x, screen_y, ticks, valid, edges, values)
            path, started, last = QPainterPath(), False, None
            for i, tick in enumerate(ticks):
                if not valid[i] or (i > 0 and not edges[i - 1]):
                    started = False
                if valid[i]:
                    point = project(tick, values[i])
                    if started:
                        path.lineTo(point)
                    else:
                        path.moveTo(point)
                        started = True
                    last = point
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.save()
            p.setClipRect(QRectF(left, top, graph_w, chart_height))
            if tier == 2:
                glow = QColor(color)
                glow.setAlpha(75)
                p.setPen(QPen(glow, 5.2))
                p.drawPath(path)
            p.setPen(QPen(curve_color, line_w))
            p.drawPath(path)
            p.setPen(QPen(curve_color, 1.0, Qt.PenStyle.DashLine))
            if self._day_start:
                for a, za, b, zb in opening_bridges(ticks, values, self._plot_slot):
                    p.drawLine(project(a, za), project(b, zb))
            if not self._day_start and self.metric_mode in ('heat', 'heat_smooth'):
                gap = self._lunch_gap_pair(ticks, valid)
                if gap:
                    a, b = gap
                    p.drawLine(project(int(ticks[a]), values[a]), project(int(ticks[b]), values[b]))
            p.restore()
            if last is not None:
                last.setY(max(top, min(bottom, last.y())))
                p.setPen(leader_pen)
                p.drawLine(last, QPointF(rect.left(), rect.center().y()))
                if tier == 2:
                    p.setPen(QPen(QColor('#ffffff'), 1.2))
                else:
                    p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(curve_color)
                p.drawEllipse(last, dot_r, dot_r)
            p.setPen(tile_border)
            p.setBrush(tile_bg)
            p.drawRoundedRect(rect, 3, 3)
            p.setFont(bold_font if tier == 2 else font)
            p.setPen(text_color)
            ref = sid in self.reference_sector_ids
            value_slot = self._day_start + (min(t, SPLIT - 1) if ref else t)
            value = float(mat[value_slot, sid]) if mat is not None else float('nan')
            unit = '' if actual_mode == 'flow' else ('pp' if actual_mode in ('heat', 'heat_smooth', 'cum_heat') else '%')
            number = f'{value:+.2f}{unit}' if np.isfinite(value) else '—'
            if self.metric_mode in ('heat', 'heat_smooth'):
                number = _momentum_value_text(d, min(t, SPLIT - 1) if ref else t, sid, value)
            title = _sector_label(d['sectors'][sid]) + (' · 午前' if ref else '')
            number_w = fm.horizontalAdvance(number) + 8
            title_w = max(0, int(rect.width() - number_w - 12))
            p.drawText(QRectF(rect.left() + 5, rect.top(), title_w, rect.height()),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       fm.elidedText(title, Qt.TextElideMode.ElideRight, title_w))
            p.drawText(QRectF(rect.right() - number_w - 4, rect.top(), number_w, rect.height()),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, number)
        p.setFont(font)

        p.setPen(QColor('#9cc0d6'))
        last_row = min(len(ids), self.flat_page + len(visible))
        p.drawText(QRectF(label_x, bottom + 4, label_w, 20),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                   f'{self.flat_page + 1 if ids else 0}–{last_row} / {len(ids)}')
        self._paint_hover_card(p, self._hover_target)

    def paintEvent(self, event):
        p = QPainter(self)
        try:
            self._paint(p)
        finally:
            p.end()

    def _paint(self, p):
        t_start = time.perf_counter()
        self._callout_leaders = []
        self._stock_leader_segments = {}
        self._hover_paths = []
        if self.data is None:
            p.fillRect(self.rect(), QColor('#071018'))
            p.setPen(QColor('#7da5be'))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '正在加载全局潮汐地形截面…')
            return
        self._assign_stock_colors()

        if self.render_style == 'flat':
            self._paint_flat(p)
            self._last_draw_ms = (time.perf_counter() - t_start) * 1000.0
            return

        w, h = max(1, self.width()), max(1, self.height())
        self._sector_callouts = []
        self._callout_rects = [
            QRectF(child.geometry())
            for child in self.children()
            if isinstance(child, QWidget) and child.isVisible() and child.width() > 0 and child.height() > 0
        ]
        geom = self._geometry()
        xx, yy, z, z_safe, valid, ticks, lane_sids, project, peak, _quads, _lo, top5, trough_id, fast_id, n_vis, z_min, z_max, lane_pos_by_sid = geom
        bg_pm = self._ensure_bg_pixmap(w, h, geom)
        p.drawPixmap(0, 0, bg_pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        fixed_callouts = []

        # 1. 自动高亮潮汐捕手当前捕获的强势板块；右侧手动选择只控制明细表。
        mat = self._plot_matrix()
        end = self._plot_slot
        start = self._day_start
        sel_ln = 0.5
        sx = sy = sval = None
        highlighted = [sid for sid in self.highlighted_sector_ids if 0 <= sid < len(self.data['sectors'])]
        if 0 <= self.selected < len(self.data['sectors']) and self.selected not in highlighted:
            highlighted.append(self.selected)
        self._sector_color_slots = {sid: color for sid, color in self._sector_color_slots.items() if sid in highlighted}
        used_colors = set(self._sector_color_slots.values())
        for sid in highlighted:
            if sid not in self._sector_color_slots:
                color_idx = next((i for i in range(len(TOP_COLORS)) if i not in used_colors), sid % len(TOP_COLORS))
                self._sector_color_slots[sid] = color_idx
                used_colors.add(color_idx)
        lane_values = mat[end, lane_sids] if len(lane_sids) else np.array([], dtype=np.float32)
        time_norms = ticks.astype(np.float32) / self._time_span
        for highlight_i, sid in enumerate(highlighted):
            sel_z = mat[ticks, sid]
            path_valid = np.isfinite(sel_z)
            is_reference = sid in self.reference_sector_ids
            if is_reference:
                path_valid &= ticks < start + SPLIT
            if not path_valid.any():
                continue
            sel_safe = np.nan_to_num(sel_z, nan=0.0).astype(np.float64)
            if not start and len(sel_safe) >= 3 and self.metric_mode not in ('vwap_bias', 'tide_level', 'heat_smooth'):
                tmp_s = sel_safe.copy()
                sel_safe[1:-1] = 0.25 * tmp_s[:-2] + 0.50 * tmp_s[1:-1] + 0.25 * tmp_s[2:]

            lane_idx = lane_pos_by_sid.get(int(sid))
            if lane_idx is None and len(lane_sids):
                ref_value = float(mat[end, sid])
                if not np.isfinite(ref_value):
                    hist_valid = np.flatnonzero(np.isfinite(mat[:end + 1, sid]))
                    if len(hist_valid):
                        ref_value = float(mat[int(hist_valid[-1]), sid])
                lane_valid = np.flatnonzero(np.isfinite(lane_values))
                if len(lane_valid):
                    if np.isfinite(ref_value):
                        lane_idx = int(lane_valid[int(np.argmin(np.abs(lane_values[lane_valid] - ref_value)))])
                    else:
                        lane_idx = int(lane_valid[len(lane_valid) // 2])
            lane_idx = int(lane_idx) if lane_idx is not None else max(0, len(lane_sids) // 2)
            lane_norm = float(lane_idx) / max(1, len(lane_sids) - 1)
            color = TOP_COLORS[self._sector_color_slots[sid]]
            hx, hy, _ = project(time_norms, lane_norm, sel_safe)
            same_half = self._connect_edges(ticks, sel_z, path_valid, gap_thr=max(2.2, peak * 0.65))
            sector_path = QPainterPath()
            in_seg = False
            for c in range(len(ticks)):
                if not path_valid[c] or (c > 0 and not same_half[c - 1]):
                    in_seg = False
                if path_valid[c]:
                    if not in_seg:
                        sector_path.moveTo(float(hx[c]), float(hy[c]))
                        in_seg = True
                    else:
                        sector_path.lineTo(float(hx[c]), float(hy[c]))
            self._cache_hover_path('sector', sid, _sector_label(self.data['sectors'][sid]),
                                   QColor(color).name(), hx, hy, ticks, path_valid, same_half, sel_z)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(color), 2.3))
            p.drawPath(sector_path)
            p.setPen(QPen(QColor(color), 1.3, Qt.PenStyle.DashLine))
            if start:
                for a, za, b, zb in opening_bridges(ticks, np.where(path_valid, sel_z, np.nan), end):
                    ax, ay, _ = project(a / self._time_span, lane_norm, za)
                    bx, by, _ = project(b / self._time_span, lane_norm, zb)
                    p.drawLine(QPointF(float(ax), float(ay)), QPointF(float(bx), float(by)))
            if not start and self.metric_mode in ('heat', 'heat_smooth'):
                gap = self._lunch_gap_pair(ticks, path_valid)
                if gap:
                    a, b = gap
                    p.drawLine(QPointF(float(hx[a]), float(hy[a])), QPointF(float(hx[b]), float(hy[b])))
            finite_path = np.flatnonzero(path_valid)
            if len(finite_path) >= 2:
                high_i = int(finite_path[int(np.argmax(sel_safe[finite_path]))])
                low_i = int(finite_path[int(np.argmin(sel_safe[finite_path]))])
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(color))
                p.drawEllipse(QPointF(float(hx[high_i]), float(hy[high_i])), 3.2, 3.2)
                p.setBrush(QColor(56, 189, 248, 230))
                p.drawEllipse(QPointF(float(hx[low_i]), float(hy[low_i])), 3.0, 3.0)
            end_i = int(finite_path[-1])
            p.setPen(QPen(QColor('#ffffff'), 1.2))
            p.setBrush(QColor(color))
            p.drawEllipse(QPointF(float(hx[end_i]), float(hy[end_i])), 4.0, 4.0)
            current_val = float(sel_z[end_i])
            tick_day, tick_slot = divmod(int(ticks[end_i]), len(MINUTES))
            time_note = ' 午前' if is_reference else ('' if ticks[end_i] == end else f' {minute_label(tick_slot)}')
            if ticks[end_i] < start:
                time_note = f' {self.replay.days[tick_day][5:]} {minute_label(tick_slot)}'
            if self.metric_mode in ('heat', 'heat_smooth') and not is_reference:
                current_momentum = _metric_value(self.data, 'heat_smooth' if self.metric_mode == 'heat_smooth' else 'heat', self.slot, sid)
                value_text = _momentum_value_text(self.data, self.slot, sid, current_momentum)
                time_note = '' if np.isfinite(current_momentum) else ' 动能缺样'
                value_text += time_note
            else:
                value_text = (f'{current_val:+.2f}{time_note}' if self.metric_mode not in ('heat', 'heat_smooth') else
                              _momentum_value_text(self.data, tick_slot, sid, current_val) + time_note)
            fixed_callouts.append(dict(key=('sector', self.data['sectors'][sid]), sid=sid,
                                       x=float(hx[end_i]), y=float(hy[end_i]) - 4.0,
                                       title=f'🔥 {_sector_label(self.data["sectors"][sid])}',
                                       value=value_text, color=color,
                                       direction=self._callout_direction(mat, sid, slot=end) if self.slot > 0 and not time_note else 0))
            if sx is None:
                sel_ln = lane_norm
                sx, sy, sval = hx, hy, path_valid

        # 1.5 多只个股走势叠加（沿用原有因果指标、午休断线和板块同车道对比）
        codes_arr = self.data.get('codes') or ()
        if len(ticks) > 1 or start:
            for st_k in self.selected_stocks:
                if not (0 <= st_k < len(codes_arr)):
                    continue
                columns = self._stock_columns(st_k)
                stock_ticks = np.arange(end + 1) if start else ticks
                stk_z = self._stock_overlay_series(st_k, stock_ticks, columns)
                if stk_z is None or not np.isfinite(stk_z).any():
                    continue
                if start:
                    stock_ticks = self._replay_ticks(stk_z[:, None], end, 24)
                    stk_z = stk_z[stock_ticks]
                overlay_color, pinned = self._stock_overlay_style(st_k)
                kval = np.isfinite(stk_z)
                z_span = max(1.0, float(z_max - z_min))
                clip_lo, clip_hi = z_min - 0.18 * z_span, z_max + 0.18 * z_span
                raw_arr = np.nan_to_num(stk_z, nan=0.0).astype(np.float64)
                stk_disp = raw_arr.copy()
                if kval.any():
                    hi_band = 0.32 * z_span
                    raw_max = float(np.max(raw_arr[kval]))
                    raw_min = float(np.min(raw_arr[kval]))
                    if raw_max > z_max:
                        over = kval & (raw_arr > z_max)
                        over_span = max(1e-6, raw_max - z_max)
                        scale_hi = min(hi_band, over_span)
                        stk_disp[over] = z_max + (raw_arr[over] - z_max) / over_span * scale_hi
                    if raw_min < z_min:
                        under = kval & (raw_arr < z_min)
                        under_span = max(1e-6, z_min - raw_min)
                        scale_lo = min(hi_band, under_span)
                        stk_disp[under] = z_min - (z_min - raw_arr[under]) / under_span * scale_lo
                same_half = self._connect_edges(stock_ticks, stk_disp, kval, gap_thr=max(2.5, peak * 0.75))
                if len(stk_disp) >= 3:
                    tmp_k = stk_disp.copy()
                    for c in range(1, len(stk_disp) - 1):
                        if kval[c - 1] and kval[c] and kval[c + 1] and same_half[c - 1] and same_half[c]:
                            stk_disp[c] = 0.25 * tmp_k[c - 1] + 0.50 * tmp_k[c] + 0.25 * tmp_k[c + 1]
                t_norm_arr = stock_ticks.astype(np.float32) / self._time_span
                kx, ky, _ = project(t_norm_arr, sel_ln, stk_disp)
                names_arr = self.data.get('names') or ()
                stock_name = str(names_arr[st_k]) if st_k < len(names_arr) and names_arr[st_k] else str(codes_arr[st_k])
                self._cache_hover_path('stock', st_k, stock_name, overlay_color, kx, ky,
                                       stock_ticks, kval, same_half, stk_z, columns)

                # 仅绘制当前聚焦个股的参考基线（并标注股票名称），避免多只叠加/重点股的昨收虚线互相重叠误导
                focus_idx = self.focus_stock if self.focus_stock in self.selected_stocks else (
                    self.selected_stocks[-1] if self.selected_stocks else -1
                )
                base_series, base_name = (
                    self._stock_dual_baseline(st_k, stock_ticks, columns)
                    if st_k == focus_idx else (None, '')
                )
                if base_series is not None:
                    bval = np.isfinite(base_series)
                    b_disp = np.clip(np.nan_to_num(base_series, nan=0.0), clip_lo, clip_hi)
                    bx_arr, by_arr, _ = project(t_norm_arr, sel_ln, b_disp)
                    base_path = QPainterPath()
                    in_b = False
                    for c in range(len(stock_ticks)):
                        if not bval[c] or (c > 0 and not same_half[c - 1]):
                            in_b = False
                        if bval[c]:
                            if not in_b:
                                base_path.moveTo(float(bx_arr[c]), float(by_arr[c]))
                                in_b = True
                            else:
                                base_path.lineTo(float(bx_arr[c]), float(by_arr[c]))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(QColor(226, 232, 240, 175), 1.35, Qt.PenStyle.DashLine))
                    p.drawPath(base_path)
                    fin_b = np.flatnonzero(bval)
                    if len(fin_b):
                        b_end = int(fin_b[-1])
                        b_raw = float(base_series[b_end])
                        p.setPen(QColor('#cbd5e1'))
                        clipped = ' · 超界' if b_raw < clip_lo or b_raw > clip_hi else ''
                        at_tick = int(stock_ticks[b_end])
                        stale = f' · {self._stock_replay_time(at_tick)}' if at_tick != end else ''
                        label = (f'{base_name} {b_raw:+.2f}%' if at_tick < start else
                                 _ruler_baseline_text(self.data, at_tick - start, st_k, self.metric_mode, b_raw))
                        text = f'{stock_name} {label}{stale}{clipped}'
                        x = min(float(bx_arr[b_end]) + 6.0, max(0.0, self.width() - p.fontMetrics().horizontalAdvance(text) - 6.0))
                        p.drawText(QPointF(x, float(by_arr[b_end]) + 4.0), text)
                stk_path = QPainterPath()
                in_k = False
                for c in range(len(stock_ticks)):
                    if not kval[c] or (c > 0 and not same_half[c - 1]):
                        in_k = False
                    if kval[c]:
                        if not in_k:
                            stk_path.moveTo(float(kx[c]), float(ky[c]))
                            in_k = True
                        else:
                            stk_path.lineTo(float(kx[c]), float(ky[c]))
                p.setBrush(Qt.BrushStyle.NoBrush)
                glow_color = QColor(overlay_color)
                glow_color.setAlpha(85)
                p.setPen(QPen(glow_color, 5.0))
                p.drawPath(stk_path)
                p.setPen(QPen(QColor(overlay_color), 2.8 if pinned else 2.3))
                p.drawPath(stk_path)
                if start:
                    p.setPen(QPen(QColor(overlay_color), 1.35, Qt.PenStyle.DashLine))
                    for a, za, b, zb in opening_bridges(stock_ticks, np.where(kval, stk_disp, np.nan), end):
                        ax, ay, _ = project(a / self._time_span, sel_ln, za)
                        bx, by, _ = project(b / self._time_span, sel_ln, zb)
                        p.drawLine(QPointF(float(ax), float(ay)), QPointF(float(bx), float(by)))
                fin_k = np.flatnonzero(kval)
                if len(fin_k) >= 2:
                    k_hi = int(fin_k[int(np.argmax(stk_disp[fin_k]))])
                    k_lo = int(fin_k[int(np.argmin(stk_disp[fin_k]))])
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QColor('#f7b731'))
                    p.drawEllipse(QPointF(float(kx[k_hi]), float(ky[k_hi])), 3.0, 3.0)
                    p.setBrush(QColor('#38bdf8'))
                    p.drawEllipse(QPointF(float(kx[k_lo]), float(ky[k_lo])), 3.0, 3.0)
                if len(fin_k):
                    k_end = int(fin_k[-1])
                    p.setPen(QPen(QColor('#ffffff'), 1.3))
                    p.setBrush(QColor(overlay_color))
                    p.drawEllipse(QPointF(float(kx[k_end]), float(ky[k_end])), 4.2, 4.2)
                    dp_sm = self.data.get('day_pct_stock')
                    vb_sm = self.data.get('vwap_bias_stock')
                    dp_v = float(dp_sm[self.slot, st_k]) if dp_sm is not None and np.isfinite(dp_sm[self.slot, st_k]) else float('nan')
                    vb_v = float(vb_sm[self.slot, st_k]) if vb_sm is not None and np.isfinite(vb_sm[self.slot, st_k]) else float('nan')
                    price_sm = self.data.get('prices')
                    price_v = float(price_sm[self.slot, st_k]) if price_sm is not None and np.isfinite(price_sm[self.slot, st_k]) else float('nan')
                    names_arr = self.data.get('names') or ()
                    nm_s = str(names_arr[st_k]) if st_k < len(names_arr) else str(codes_arr[st_k])
                    dp_txt = f"{dp_v:+.1f}%" if np.isfinite(dp_v) else "—"
                    price_txt = f'{price_v:.2f}' if np.isfinite(price_v) else '—'
                    vb_txt = f' 距均{vb_v:+.1f}%' if np.isfinite(vb_v) else ' 距均—'
                    tick = stock_ticks[k_end]
                    history = f' · 参考 {self._stock_replay_time(tick)}' if tick < start else ''
                    mark = '📌' if pinned else '⚡'
                    fixed_callouts.append(dict(key=('stock', str(codes_arr[st_k])), x=float(kx[k_end]),
                                               y=float(ky[k_end]), title=f'{mark}{nm_s}',
                                               value=f'{price_txt} {dp_txt}{vb_txt}{history}', color=overlay_color,
                                               leader=Qt.PenStyle.SolidLine if pinned else Qt.PenStyle.DotLine,
                                               direction=self._callout_direction(price_sm, st_k)))

        self._paint_fixed_callouts(p, fixed_callouts)
        occupied_bottom = max((QRectF(child.geometry()).bottom() for child in self.children()
                               if isinstance(child, QWidget) and child.isVisible()), default=10.0)
        self._paint_stock_day_summary(p, QRectF(12, min(occupied_bottom + 8, max(8, h - 54)),
                                               max(1, w * 0.48 - 12), 46))

        # 2. 绘制关键山峰(Top2) / 增速峰 / 低洼谷地 悬浮标牌
        if len(lane_sids) and len(ticks):
            sid_to_lane = {int(sid): i for i, sid in enumerate(lane_sids)}
            markers: List[Tuple[int, str, str]] = []
            if len(top5) >= 1 and int(top5[0]) in sid_to_lane:
                s0 = int(top5[0])
                markers.append((s0, f"{_sector_label(self.data['sectors'][s0])} {mat[end, s0]:+.2f}", '#ff5e57'))
            if fast_id >= 0 and fast_id != (int(top5[0]) if len(top5) else -1) and fast_id in sid_to_lane:
                acc = self.data.get('accel')
                av = float(acc[self.slot, fast_id]) if acc is not None else 0.0
                markers.append((fast_id, f"⚡ {_sector_label(self.data['sectors'][fast_id])} Δ{av:+.2f}", '#f7b731'))
            if trough_id >= 0 and trough_id in sid_to_lane:
                markers.append((trough_id, f"低洼 {_sector_label(self.data['sectors'][trough_id])} {mat[end, trough_id]:+.2f}", '#38bdf8'))
            for sid, lbl, col in markers:
                if sid in highlighted:
                    continue
                r = sid_to_lane[sid]
                if valid[r, -1]:
                    self._draw_callout(p, float(xx[r, -1]), float(yy[r, -1]), lbl, col)

        # 2.5 高级回放标记锚点（显示用户在 3D 地形上 📌 钉住的时间点与标后涨跌幅）
        if self.pinned_tracks and len(lane_sids) and len(ticks):
            dp_m = self.data.get('day_pct')
            end_vals_m = np.nan_to_num(mat[end, lane_sids], nan=0.0)
            for p_sid, trk in list(self.pinned_tracks.items()):
                if not (0 <= p_sid < len(self.data['sectors'])):
                    continue
                pin_slot = int(trk.get('pin_slot', -1))
                if not (0 <= pin_slot <= self.slot):
                    continue
                sel_pos_p = np.flatnonzero(lane_sids == p_sid)
                if len(sel_pos_p):
                    ln_p = float(int(sel_pos_p[0])) / max(1, len(lane_sids) - 1)
                else:
                    cur_vp = mat[end, p_sid]
                    cur_lp = float(cur_vp) if np.isfinite(cur_vp) else 0.0
                    ln_p = float(np.searchsorted(end_vals_m, cur_lp)) / max(1, len(lane_sids) - 1)
                plot_pin = start + pin_slot
                z_pin = float(mat[plot_pin, p_sid]) if np.isfinite(mat[plot_pin, p_sid]) else 0.0
                t_norm_p = float(plot_pin) / self._time_span
                px_m, py_m, _ = project(t_norm_p, ln_p, z_pin)
                px_b, py_b, _ = project(t_norm_p, ln_p, 0.0)
                p.setPen(QPen(QColor(251, 191, 36, 200), 1.4, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(float(px_b), float(py_b)), QPointF(float(px_m), float(py_m)))
                diamond = QPolygonF(
                    (
                        QPointF(float(px_m), float(py_m) - 5.5),
                        QPointF(float(px_m) + 5.5, float(py_m)),
                        QPointF(float(px_m), float(py_m) + 5.5),
                        QPointF(float(px_m) - 5.5, float(py_m)),
                    )
                )
                p.setPen(QPen(QColor('#fef08a'), 1.2))
                p.setBrush(QColor('#f59e0b'))
                p.drawPolygon(diamond)
                dp_cur = float(dp_m[self.slot, p_sid]) if dp_m is not None and np.isfinite(dp_m[self.slot, p_sid]) else 0.0
                delta_p = dp_cur - float(trk.get('pin_sec_pct', dp_cur))
                pin_lbl = f"📌{trk.get('pin_time_str', '')} {_sector_label(self.data['sectors'][p_sid])[:6]} {delta_p:+.1f}%"
                self._draw_callout(p, float(px_m), float(py_m) - 6.0, pin_lbl, '#f59e0b', fill_alpha=225)

        # 4. 右下角热力色谱图例尺（留足文字边距不重叠）
        bar_x, bar_y, bar_w, bar_h = w - 52, h - 140, 10, 108
        grad = QLinearGradient(bar_x, bar_y, bar_x, bar_y + bar_h)
        grad.setColorAt(0.0, QColor(255, 59, 48))
        grad.setColorAt(0.25, QColor(245, 185, 45))
        grad.setColorAt(0.50, QColor(22, 181, 162))
        grad.setColorAt(0.75, QColor(0, 114, 178))
        grad.setColorAt(1.0, QColor(12, 42, 108))
        p.setPen(QPen(QColor('#2c4b66'), 1))
        p.setBrush(grad)
        p.drawRoundedRect(bar_x, bar_y, bar_w, bar_h, 2, 2)
        p.setPen(QColor('#9cc0d6'))
        p.drawText(bar_x + 14, bar_y + 10, f'+{peak:.1f}')
        p.drawText(bar_x + 14, bar_y + bar_h // 2 + 4, '0.0')
        p.drawText(bar_x + 14, bar_y + bar_h, f'-{peak:.1f}')

        # 5. 左下角半透明 HUD 状态卡（彻底避让左上角悬浮捕手卡片）
        self._last_draw_ms = (time.perf_counter() - t_start) * 1000.0
        metric_cn = {
            'vwap_bias': '模型均价水尺 (%)',
            'tide_level': '当日潮汐 (海平面%)',
            'lift': '低洼弹升 (谷底拉升%)',
            'heat_smooth': '5m动能 · 灰色/虚线为缺样连接 · 非涨幅',
            'cum_heat': '当日累计超额 (pp)',
            'heat': '5m 爆发动能 (pp)',
            'flow': '量价资金流向',
        }.get(self.metric_mode, '板块强度')
        if self.replay is not None:
            tag = '历史水位' if self.replay.live_overlay else '连续梯度'
            metric_cn = tag + ' · ' + metric_cn
        if (_replay_previous_day(self.replay, self.slot) and n_vis == 0
                and valid[:, (ticks >= start - REPLAY_OPENING_MINUTES) & (ticks < start)].any()):
            metric_cn += ' · 虚线为前日参考'
        up_r = self.data.get('market_up_ratio')
        mkt_up = float(up_r[self.slot]) if up_r is not None and np.isfinite(up_r[self.slot]) else float('nan')
        up_txt = f' · 全市场涨家 {mkt_up:.0f}%' if np.isfinite(mkt_up) else ''
        w_txt = ''
        nvr_arr = self.data.get('market_water_norm_vr')
        wp_arr = self.data.get('market_wave_phase')
        if nvr_arr is not None and 0 <= self.slot < len(nvr_arr) and np.isfinite(nvr_arr[self.slot]):
            from ats.fusion.tide_water_and_race import WAVE_SHORT_LABELS
            wp_i = int(wp_arr[self.slot]) if (wp_arr is not None and 0 <= self.slot < len(wp_arr)) else 0
            w_txt = f' · 💧{float(nvr_arr[self.slot]):.2f}x {WAVE_SHORT_LABELS.get(wp_i, "")}'.rstrip()
        hud_line = f'{metric_cn} · {n_vis} 板块{up_txt}{w_txt}'
        if self.metric_mode == 'vwap_bias' and n_vis == 0:
            hud_line += ' · 当前水尺缺失'

        fm = p.fontMetrics()
        hud_w = min(max(120, w - 78), fm.horizontalAdvance(hud_line) + 24)
        hud_y = max(8, h - 30)
        p.setPen(QPen(QColor('#1e3a52'), 1))
        p.setBrush(QColor(8, 18, 28, 210))
        p.drawRoundedRect(8, hud_y, int(hud_w), 22, 5, 5)
        max_txt_w = max(80, int(hud_w) - 16)
        p.setPen(QColor('#e2f1fa'))
        p.drawText(16, hud_y + 16, fm.elidedText(hud_line, Qt.TextElideMode.ElideRight, max_txt_w))
        self._paint_hover_card(p, self._hover_target)

    def _hit_lane_detail(self, px: float, py: float) -> Tuple[int, float, int]:
        if self._mesh_cache is None:
            return -1, 1e9, self._plot_slot
        xx, yy, _z, _zs, valid, ticks, lane_sids, *_ = self._mesh_cache
        if not len(lane_sids) or xx.shape[1] == 0:
            return -1, 1e9, self._plot_slot
        dx = xx - px
        dy = yy - py
        dist2 = np.where(valid, dx * dx + dy * dy, np.inf)
        if not np.isfinite(dist2).any():
            return -1, 1e9, self._plot_slot
        r, c = np.unravel_index(int(np.argmin(dist2)), dist2.shape)
        min_d2 = float(dist2[r, c])
        if min_d2 <= 625.0:  # 25px 容差，方便直接点中山峰与低洼面片
            return int(lane_sids[r]), min_d2, int(ticks[c])
        return -1, min_d2, self._plot_slot

    def _hit_lane(self, px: float, py: float) -> Tuple[int, float]:
        sid, distance2, _tick = self._hit_lane_detail(px, py)
        return sid, distance2

    def _hit_stock_leader_detail(self, pos: QPointF, tolerance: float = 9.0):
        """返回命中的个股指引线及屏幕距离平方。"""
        best_key = None
        best_d2 = tolerance * tolerance
        px, py = float(pos.x()), float(pos.y())
        for key, (start, end) in reversed(tuple(self._stock_leader_segments.items())):
            dx, dy = end.x() - start.x(), end.y() - start.y()
            length2 = dx * dx + dy * dy
            if length2 <= 1e-8:
                t = 0.0
            else:
                t = max(0.0, min(1.0, ((px - start.x()) * dx + (py - start.y()) * dy) / length2))
            qx, qy = start.x() + t * dx, start.y() + t * dy
            d2 = (px - qx) ** 2 + (py - qy) ** 2
            if d2 <= best_d2:
                best_key, best_d2 = key, d2
        return best_key, best_d2 if best_key is not None else float('inf')

    def _hit_stock_leader(self, pos: QPointF, tolerance: float = 9.0):
        return self._hit_stock_leader_detail(pos, tolerance)[0]

    def _stock_callout_at(self, pos: QPointF):
        key = next((key for key, rect in reversed(list(self._fixed_callout_rects.items()))
                    if key[0] == 'stock' and rect.contains(pos)), None)
        return key if key is not None else self._hit_stock_leader(pos)

    def _cache_hover_path(self, kind, index, name, color, xs, ys, ticks, valid,
                          connected=None, values=None, columns=None):
        count = min(len(xs), len(ys), len(ticks), len(valid))
        if count < 2:
            return
        points = np.column_stack((np.asarray(xs[:count], dtype=np.float64),
                                  np.asarray(ys[:count], dtype=np.float64)))
        valid_points = np.asarray(valid[:count], dtype=bool) & np.isfinite(points).all(axis=1)
        connected_edges = valid_points[:-1] & valid_points[1:]
        if connected is not None:
            connected_edges &= np.asarray(connected[:count - 1], dtype=bool)
        edge_ids = np.flatnonzero(connected_edges)
        if not len(edge_ids):
            return
        value_array = (np.asarray(values[:count], dtype=np.float64) if values is not None
                       else np.full(count, np.nan, dtype=np.float64))
        tick_array = np.asarray(ticks[:count], dtype=np.int32)
        self._hover_paths.append({
            'kind': kind, 'index': int(index), 'name': str(name), 'color': color,
            'start': points[edge_ids], 'end': points[edge_ids + 1],
            'tick_start': tick_array[edge_ids], 'tick_end': tick_array[edge_ids + 1],
            'value_start': value_array[edge_ids], 'value_end': value_array[edge_ids + 1],
            'columns': columns,
        })

    def _hit_hover_paths(self, pos: QPointF, tolerance: float = 10.0):
        px, py = float(pos.x()), float(pos.y())
        best_d2 = tolerance * tolerance
        best = None
        for path in reversed(self._hover_paths):
            starts, ends = path['start'], path['end']
            delta = ends - starts
            length2 = np.einsum('ij,ij->i', delta, delta)
            rel = np.array((px, py), dtype=np.float64) - starts
            t = np.divide(np.einsum('ij,ij->i', rel, delta), length2,
                          out=np.zeros_like(length2), where=length2 > 1e-8)
            t = np.clip(t, 0.0, 1.0)
            nearest = starts + delta * t[:, None]
            residual = np.array((px, py), dtype=np.float64) - nearest
            dist2 = np.einsum('ij,ij->i', residual, residual)
            segment = int(np.argmin(dist2))
            if float(dist2[segment]) > best_d2 or (best is not None and float(dist2[segment]) >= best_d2):
                continue
            use_end = t[segment] >= 0.5
            best_d2 = float(dist2[segment])
            best = {
                'kind': path['kind'], 'index': path['index'], 'name': path['name'],
                'color': path['color'], 'tick': int(path['tick_end' if use_end else 'tick_start'][segment]),
                'value': float(path['value_end' if use_end else 'value_start'][segment]),
                'columns': path['columns'], 'x': float(nearest[segment, 0]), 'y': float(nearest[segment, 1]),
                'distance2': float(dist2[segment]),
            }
        return best

    def _hover_target_at(self, pos: QPointF):
        if self.data is None:
            return None
        codes = (self.data.get('codes') or ()) if self.data is not None else ()
        rect_key = next((key for key, rect in reversed(list(self._fixed_callout_rects.items()))
                         if key[0] == 'stock' and rect.contains(pos)), None)
        curve_target = self._hit_hover_paths(pos)
        leader_key, leader_d2 = self._hit_stock_leader_detail(pos)
        key = rect_key
        if key is None and leader_key is not None and (
                curve_target is None or leader_d2 < curve_target.get('distance2', float('inf'))):
            key = leader_key
        if key is not None and key[1] in codes:
            stock = codes.index(key[1])
            path = next((p for p in self._hover_paths if p['kind'] == 'stock' and p['index'] == stock), None)
            names = self.data.get('names') or ()
            return {
                'kind': 'stock', 'index': stock,
                'name': str(names[stock]) if stock < len(names) and names[stock] else str(codes[stock]),
                'color': path['color'] if path else '#38bdf8',
                'tick': self._plot_slot, 'value': float('nan'),
                'columns': path['columns'] if path else None,
                'x': float(pos.x()), 'y': float(pos.y()),
            }
        if curve_target is not None:
            return curve_target
        if self.render_style == 'flat':
            sid = next((sid for rect, sid in self._flat_tiles if rect.contains(pos)), -1)
            if sid >= 0:
                mat = self._plot_matrix()
                tick = self._plot_slot
                value = float(mat[tick, sid]) if mat is not None and tick < mat.shape[0] else float('nan')
                return {'kind': 'sector', 'index': sid, 'name': _sector_label(self.data['sectors'][sid]),
                        'color': '#38bdf8', 'tick': tick, 'value': value,
                        'x': float(pos.x()), 'y': float(pos.y())}
            return None
        sid, d2, tick = self._hit_lane_detail(float(pos.x()), float(pos.y()))
        if sid >= 0 and d2 <= 256.0:
            mat = self._plot_matrix()
            value = float(mat[tick, sid]) if mat is not None and tick < mat.shape[0] else float('nan')
            color_index = self._sector_color_slots.get(sid)
            color = TOP_COLORS[color_index] if color_index is not None else '#38bdf8'
            return {'kind': 'sector', 'index': sid, 'name': _sector_label(self.data['sectors'][sid]),
                    'color': color, 'tick': tick, 'value': value,
                    'x': float(pos.x()), 'y': float(pos.y())}
        return None

    def _hover_card_text(self, target):
        tick = max(0, int(target.get('tick', self._plot_slot)))
        day_idx, minute_idx = divmod(tick, len(MINUTES))
        time_text = minute_label(minute_idx)
        if self.replay is not None and tick < self._day_start and day_idx < len(self.replay.days):
            time_text = f"{self.replay.days[day_idx][5:]} {time_text}"
        if target['kind'] == 'stock':
            index = target['index']
            columns = target.get('columns') or {}

            def value_at(key):
                values = columns.get(key)
                if values is None or tick >= len(values):
                    return float('nan')
                value = float(values[tick])
                return value if np.isfinite(value) else float('nan')

            price = float('nan')
            prices = self.data.get('prices') if self.data is not None else None
            price_slot = tick - self._day_start
            if (prices is not None and self._day_start <= tick <= self._plot_slot
                    and 0 <= price_slot < prices.shape[0] and index < prices.shape[1]):
                candidate = float(prices[price_slot, index])
                if np.isfinite(candidate) and candidate > 0:
                    price = candidate
            day_pct = value_at('day_pct_stock')
            bias = value_at('vwap_bias_stock')
            price_text = f'{price:.2f}' if np.isfinite(price) else '—'
            pct_text = f'{day_pct:+.1f}%' if np.isfinite(day_pct) else '—'
            bias_text = f'{bias:+.2f}%' if np.isfinite(bias) else '—'
            return f"股 · {target['name']}", f'{time_text} · 现价 {price_text} · 当日 {pct_text} · 距均 {bias_text}'

        value = float(target.get('value', float('nan')))
        value_text = f'{value:+.2f}' if np.isfinite(value) else '—'
        metric_labels = {
            'vwap_bias': '水尺', 'tide_level': '潮汐', 'lift': '弹升',
            'heat': '动能', 'heat_smooth': '动能', 'cum_heat': '累计', 'flow': '量价',
        }
        unit = '' if self.metric_mode == 'flow' else ('pp' if self.metric_mode in ('heat', 'heat_smooth', 'cum_heat') else '%')
        metric = metric_labels.get(self.metric_mode, '指标')
        return f"板 · {target['name']}", f'{time_text} · {metric} {value_text}{unit}'

    def _paint_hover_card(self, p, target):
        if not target:
            return
        title, detail = self._hover_card_text(target)
        metrics = p.fontMetrics()
        max_width = max(120.0, float(self.width() - 16))
        card_w = min(max_width, max(metrics.horizontalAdvance(title), metrics.horizontalAdvance(detail)) + 16.0)
        line_h = metrics.height() + 2.0
        card_h = line_h * 2 + 10.0
        anchor_x, anchor_y = float(target['x']), float(target['y'])
        x = anchor_x + 12.0
        y = anchor_y + 12.0
        if x + card_w > self.width() - 6.0:
            x = anchor_x - card_w - 12.0
        if y + card_h > self.height() - 6.0:
            y = anchor_y - card_h - 12.0
        x = max(6.0, min(float(self.width()) - card_w - 6.0, x))
        y = max(6.0, min(float(self.height()) - card_h - 6.0, y))
        rect = QRectF(x, y, card_w, card_h)
        p.save()
        p.setPen(QPen(QColor(target.get('color', '#38bdf8')), 1.0))
        p.setBrush(QColor(7, 16, 24, 238))
        p.drawRoundedRect(rect, 4.0, 4.0)
        p.setPen(QColor('#f1f5f9'))
        p.drawText(QRectF(rect.left() + 8, rect.top() + 4, rect.width() - 16, line_h),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   metrics.elidedText(title, Qt.TextElideMode.ElideRight, int(rect.width() - 16)))
        p.setPen(QColor('#c7e7f7'))
        p.drawText(QRectF(rect.left() + 8, rect.top() + 4 + line_h, rect.width() - 16, line_h),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   metrics.elidedText(detail, Qt.TextElideMode.ElideRight, int(rect.width() - 16)))
        p.restore()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            if self.render_style == 'flat' and self._flat_nav_hover:
                action = next((name for name, rect in self._flat_nav_rects if rect.contains(event.position())), None)
                if action:
                    size = max(1, getattr(self, '_flat_page_size', 24))
                    last = max(0, len(self.flat_sector_ids) - size)
                    self.flat_page = {'顶部': 0, '上翻': max(0, self.flat_page - size),
                                      '下翻': min(last, self.flat_page + size), '底部': last}[action]
                    self.origin = None
                    self.update()
                    event.accept()
                    return
            self.origin = event.position()
            self.dragged = False
            self._callout_drag = any(rect.contains(self.origin) for rect in self._fixed_callout_rects.values())

    def keyPressEvent(self, event):
        if (
            event.key() == Qt.Key.Key_X
            and not (event.modifiers() & (
                Qt.KeyboardModifier.ControlModifier
                | Qt.KeyboardModifier.AltModifier
                | Qt.KeyboardModifier.MetaModifier
            ))
        ):
            self.double_size_requested.emit()
            event.accept()
            return
        key = event.key() - Qt.Key.Key_0
        if key in self.VIEW_PRESET_SLOTS:
            mods = event.modifiers()
            if mods in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier) and self.load_view_preset(key):
                event.accept()
                return
            if mods == Qt.KeyboardModifier.ControlModifier:
                self.save_view_preset(key)
                event.accept()
                return
        super().keyPressEvent(event)

    def mouseMoveEvent(self, event):
        if self.origin is None:
            nav_changed = False
            if self.render_style == 'flat':
                hover = any(rect.adjusted(-2, -3, 2, 3).contains(event.position())
                            for _, rect in self._flat_nav_rects)
                nav_changed = hover != self._flat_nav_hover
                self._flat_nav_hover = hover
            old = self._hover_target
            target = self._hover_target_at(event.position())
            self._hover_target = target
            self._hover_info = None
            self.setToolTip('')
            if target is not None:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            else:
                self.unsetCursor()
            changed = (old is None) != (target is None)
            if old is not None and target is not None:
                changed = any(old.get(key) != target.get(key) for key in ('kind', 'index', 'tick', 'name'))
                changed = changed or abs(old.get('x', 0.0) - target.get('x', 0.0)) >= 3.0
                changed = changed or abs(old.get('y', 0.0) - target.get('y', 0.0)) >= 3.0
            if changed or nav_changed:
                self.update()
            return
        delta = event.position() - self.origin
        if not self.dragged and delta.manhattanLength() < 4:
            return
        self.dragged = True
        self._hover_info = None
        self._hover_target = None
        self._hover_paths = []
        if self._callout_drag:
            self.callout_offset_x = max(-1.0, min(1.0, self.callout_offset_x + delta.x() / max(1, self.width())))
            self.callout_offset_y = max(-1.0, min(1.0, self.callout_offset_y + delta.y() / max(1, self.height())))
            self.origin = event.position()
            self.update()
            return
        if self.render_style == 'flat':
            self.origin = event.position()
            return
        self.begin_lod_interaction()
        self.angle += delta.x() * 0.008
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.vertical_pan = max(-0.32, min(0.32, self.vertical_pan + delta.y() / max(1.0, float(self.height()))))
        else:
            self.tilt = max(-0.95, min(0.95, self.tilt + delta.y() * 0.005))
        self.origin = event.position()
        self._mesh_cache = None
        self.update()

    def leaveEvent(self, event):
        nav_was_hovered = self._flat_nav_hover
        if self._flat_nav_hover:
            self._flat_nav_hover = False
        had_hover = self._hover_info is not None or self._hover_target is not None
        self._hover_info = None
        self._hover_target = None
        if had_hover or nav_was_hovered:
            self.update()
        self.setToolTip('')
        self.unsetCursor()
        super().leaveEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta != 0:
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.callout_scale = max(0.7, min(1.6, self.callout_scale * (1.08 if delta > 0 else 1 / 1.08)))
                self.camera_changed.emit(self.angle, self.tilt, self.zoom)
                self.update()
                event.accept()
                return
            factor = 1.08 if delta > 0 else 0.92
            self.zoom = max(0.65, min(1.85, self.zoom * factor))
            self._mesh_cache = None
            self._hover_target = None
            self._hover_paths = []
            self._sync_flat_stock_overlay()
            self.update()
            self.camera_changed.emit(self.angle, self.tilt, self.zoom)
            event.accept()

    def mouseReleaseEvent(self, event):
        if self.origin is not None:
            if self.dragged:
                if not self._callout_drag and self.render_style != 'flat':
                    self._lod_timer.start()
                self.camera_changed.emit(self.angle, self.tilt, self.zoom)
            else:
                stock_key = next((key for key, rect in reversed(list(self._fixed_callout_rects.items()))
                                  if key[0] == 'stock' and rect.contains(event.position())), None)
                if stock_key is not None and self.data is not None:
                    codes = self.data.get('codes') or ()
                    if stock_key[1] in codes:
                        self.stock_picked.emit(codes.index(stock_key[1]))
                    self.origin = None
                    self._callout_drag = False
                    return
                path_target = self._hit_hover_paths(event.position())
                leader_key, leader_d2 = self._hit_stock_leader_detail(event.position())
                if path_target is not None and path_target['distance2'] <= leader_d2:
                    if path_target['kind'] == 'stock':
                        self.stock_leader_picked.emit(path_target['index'])
                    else:
                        self.picked.emit(path_target['index'])
                    self.origin = None
                    self._callout_drag = False
                    return
                if leader_key is not None and self.data is not None:
                    codes = self.data.get('codes') or ()
                    if leader_key[1] in codes:
                        self.stock_leader_picked.emit(codes.index(leader_key[1]))
                    self.origin = None
                    self._callout_drag = False
                    return
                if self.render_style == 'flat':
                    hit_sid = next((sid for rect, sid in self._flat_tiles if rect.contains(event.position())), -1)
                    if hit_sid >= 0:
                        self.picked.emit(hit_sid)
                    self.origin = None
                    self._callout_drag = False
                    return
                if self._mesh_cache is not None:
                    hit_sid = next((sid for rect, sid in reversed(self._sector_callouts) if rect.contains(event.position())), -1)
                    if hit_sid < 0:
                        hit_sid, _ = self._hit_lane(float(event.position().x()), float(event.position().y()))
                    if hit_sid >= 0:
                        self.picked.emit(hit_sid)
        self.origin = None
        self._callout_drag = False

    def reset_camera(self):
        self.angle, self.tilt, self.zoom, self.vertical_pan = self.DEFAULT_CAMERA
        self._interacting = False
        self._mesh_cache = None
        self._bg_pixmap = None
        self._hover_target = None
        self._hover_paths = []
        self.update()
        self.camera_changed.emit(self.angle, self.tilt, self.zoom)

    def set_view_presets(self, presets: Optional[dict]):
        cleaned: Dict[str, dict] = {}
        if isinstance(presets, dict):
            for slot_i in self.VIEW_PRESET_SLOTS:
                raw = presets.get(str(slot_i))
                if not isinstance(raw, dict):
                    continue
                try:
                    cleaned[str(slot_i)] = {
                        'angle': round(float(raw.get('angle', self.DEFAULT_CAMERA[0])), 4),
                        'tilt': round(max(-0.95, min(0.95, float(raw.get('tilt', self.DEFAULT_CAMERA[1])))), 4),
                        'zoom': round(max(0.65, min(1.85, float(raw.get('zoom', self.DEFAULT_CAMERA[2])))), 4),
                        'vertical_pan': round(max(-0.32, min(0.32, float(raw.get('vertical_pan', self.DEFAULT_CAMERA[3])))), 4),
                        'callout_x': round(max(-1.0, min(1.0, float(raw.get('callout_x', 0.0)))), 4),
                        'callout_y': round(max(-1.0, min(1.0, float(raw.get('callout_y', 0.0)))), 4),
                        'callout_scale': round(max(0.7, min(1.6, float(raw.get('callout_scale', 1.0)))), 4),
                    }
                except (TypeError, ValueError):
                    continue
        self.view_presets = cleaned

    def save_view_preset(self, slot_idx: int):
        key = str(int(slot_idx))
        if int(slot_idx) not in self.VIEW_PRESET_SLOTS:
            return
        self.view_presets[key] = {
            'angle': round(float(self.angle), 4),
            'tilt': round(float(self.tilt), 4),
            'zoom': round(float(self.zoom), 4),
            'vertical_pan': round(float(self.vertical_pan), 4),
            'callout_x': round(float(self.callout_offset_x), 4),
            'callout_y': round(float(self.callout_offset_y), 4),
            'callout_scale': round(float(self.callout_scale), 4),
        }
        self.view_presets_changed.emit(dict(self.view_presets))

    def load_view_preset(self, slot_idx: int) -> bool:
        preset = self.view_presets.get(str(int(slot_idx)))
        if not isinstance(preset, dict):
            return False
        self.callout_offset_x = preset.get('callout_x', 0.0)
        self.callout_offset_y = preset.get('callout_y', 0.0)
        self.callout_scale = preset.get('callout_scale', 1.0)
        self.set_camera(
            preset.get('angle', self.DEFAULT_CAMERA[0]),
            preset.get('tilt', self.DEFAULT_CAMERA[1]),
            preset.get('zoom', self.DEFAULT_CAMERA[2]),
            preset.get('vertical_pan', self.DEFAULT_CAMERA[3]),
        )
        self.camera_changed.emit(self.angle, self.tilt, self.zoom)
        return True

    def mouseDoubleClickEvent(self, event):
        stock_key = self._stock_callout_at(event.position())
        if stock_key is not None and self.data is not None:
            codes = self.data.get('codes') or ()
            if stock_key[1] in codes:
                self.stock_double_picked.emit(codes.index(stock_key[1]))
            return
        path_target = self._hit_hover_paths(event.position())
        leader_key, leader_d2 = self._hit_stock_leader_detail(event.position())
        if path_target is not None and path_target['distance2'] <= leader_d2:
            if path_target['kind'] == 'stock':
                self.stock_double_picked.emit(path_target['index'])
            else:
                self.picked.emit(path_target['index'])
            return
        if leader_key is not None and self.data is not None:
            codes = self.data.get('codes') or ()
            if leader_key[1] in codes:
                self.stock_double_picked.emit(codes.index(leader_key[1]))
            return
        if self.render_style == 'flat':
            return
        self.reset_camera()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        stock_key = self._stock_callout_at(QPointF(event.pos()))
        focus_action = None
        if stock_key is not None:
            code = stock_key[1]
            text = '取消潮汐重点关注' if code in self._tide_favorite_codes else '设为潮汐重点关注'
            focus_action = menu.addAction(f'{text} {code}')
        menu.addAction('拖动标签移动整体 · Ctrl+滚轮缩放标签').setEnabled(False)
        act_reset_labels = menu.addAction('复位标签位置与大小')
        act_reset = menu.addAction('复位 3D 视角与缩放 (Reset)')
        act_catch = menu.addAction('重置捕手悬浮窗位置')
        act_flat_stk = menu.addAction('重置个股悬浮窗位置与大小')
        preset_menu = menu.addMenu('常用视图位置 (持久化)')
        load_actions = {}
        save_actions = {}
        for slot_i in self.VIEW_PRESET_SLOTS:
            saved = self.view_presets.get(str(slot_i))
            if isinstance(saved, dict):
                desc = f"俯角{saved.get('tilt', 0.0):.2f} 缩放{saved.get('zoom', 1.0):.2f}"
                act_load = preset_menu.addAction(f'加载 视图位置 {slot_i} ({desc})')
            else:
                act_load = preset_menu.addAction(f'加载 视图位置 {slot_i} (未保存)')
                act_load.setEnabled(False)
            load_actions[act_load] = slot_i
        preset_menu.addSeparator()
        for slot_i in self.VIEW_PRESET_SLOTS:
            act_save = preset_menu.addAction(f'保存当前视角到 视图位置 {slot_i}')
            save_actions[act_save] = slot_i
        remove_actions = {}
        codes = (self.data.get('codes') or ()) if self.data is not None else ()
        removable = [idx for idx in self.selected_stocks if 0 <= idx < len(codes) and codes[idx] not in self._tide_favorite_codes]
        if removable:
            remove_menu = menu.addMenu(f'移除单条叠加 ({len(removable)})')
            names = self.data.get('names') or () if self.data is not None else ()
            for stock_idx in removable:
                code = str(codes[stock_idx]) if 0 <= stock_idx < len(codes) else str(stock_idx)
                name = str(names[stock_idx]) if 0 <= stock_idx < len(names) else ''
                action = remove_menu.addAction(f'{code} {name}'.strip())
                remove_actions[action] = stock_idx
        act_clr_stk = menu.addAction(f'清空临时叠加个股走势 ({len(removable)})')
        act_clr_stk.setEnabled(bool(removable))
        chosen = menu.exec(event.globalPos())
        if focus_action is not None and chosen == focus_action:
            self.tide_favorite_toggled.emit(stock_key[1])
        elif chosen == act_reset_labels:
            self.callout_offset_x = self.callout_offset_y = 0.0
            self.callout_scale = 1.0
            self.camera_changed.emit(self.angle, self.tilt, self.zoom)
            self.update()
        elif chosen == act_reset:
            self.reset_camera()
        elif chosen == act_catch:
            self.reset_catch_pos_requested.emit()
        elif chosen == act_flat_stk:
            self.flat_stock_overlay.reset_layout()
        elif chosen in load_actions:
            self.load_view_preset(load_actions[chosen])
        elif chosen in save_actions:
            self.save_view_preset(save_actions[chosen])
        elif chosen == act_clr_stk:
            self.set_selected_stock(-1)
            self.clear_stock_overlay_requested.emit()
        elif chosen in remove_actions:
            stock_idx = remove_actions[chosen]
            self.remove_selected_stock(stock_idx)
            self.stock_overlay_removed.emit(stock_idx)


class TideSectorModel(QAbstractTableModel):
    """全量板块雷达表：Top 5 置顶高亮展示，并支持查看 VWAP水尺、谷底弹升、缩量与低洼板块。"""

    HEADERS = ('#', '板块', '水尺%', '均涨%', '弹升%', '持续m', '采样量比', '涨家%', '结构 / 时序', '梯队', '量价强度', '采样额', '连续水位%')
    WATER_COLUMN = len(HEADERS) - 1

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data_frame: Optional[dict] = None
        self.slot = 0
        self.rows: List[Tuple[int, int]] = []  # (sector_id, global_rank_1_based)
        self.metric_mode = 'vwap_bias'
        self.metric = None
        self.water = None

    def set_frame(self, frame: Optional[dict], slot: int, rows: List[Tuple[int, int]], metric_mode: str = 'vwap_bias', water=None):
        self.beginResetModel()
        self.data_frame = frame
        self.slot = int(slot)
        self.rows = rows
        self.metric_mode = metric_mode or 'vwap_bias'
        self.metric = _metric_matrix(frame, self.metric_mode, self.slot)[0] if frame is not None else None
        self.water = water
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if role not in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.ForegroundRole,
            Qt.ItemDataRole.BackgroundRole,
            Qt.ItemDataRole.TextAlignmentRole,
            Qt.ItemDataRole.ToolTipRole,
        ):
            return None
        if not index.isValid() or self.data_frame is None:
            return None
        sid, global_rk = self.rows[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.BackgroundRole:
            if 1 <= global_rk <= 5:
                return _CLR_TOP_BG_A if global_rk <= 2 else _CLR_TOP_BG_B
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter) if col == 1 else int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        d, t = self.data_frame, self.slot
        if col == self.WATER_COLUMN:
            return self._water_data(sid, role)
        tier = int(_metric_value(d, 'sector_tier', t, sid, 0))
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == 3:
                return '当前有效成分股的当日涨跌幅等权平均，非交易所或行情平台发布的板块指数。'
            if col == 10:
                return '量价方向强度：采样量额与价格变化的综合指标；缺量额时使用广度代理，不是主力净流入。'
            if col == 11:
                return '板块成分股当前可用采样成交额之和；采样时间可能不同，不是全天成交额或资金净流入。'
            peers = int(_metric_value(d, 'sector_peers', t, sid, 0))
            sources = d.get('sector_sources') or ()
            source = sources[sid] if sid < len(sources) else '板块来源未确认'
            if d['sectors'][sid] in (d.get('tdx_capped') or ()):
                source += ' · 通达信接口达到400股上限，当前使用参考名册'
            details = []
            for key, label, fmt in (('lift', '弹升', '+.1f'), ('sustain', '持续分钟', '.0f'),
                                    ('vol_ratio', '采样量比', '.2f'), ('breadth', '涨家%', '.0f')):
                value = _metric_value(d, key, t, sid)
                if np.isfinite(value):
                    details.append(f'{label} {value:{fmt}}')
            return (f"{d['sectors'][sid]} · {SECTOR_TIERS[tier]}\n来源：{source}\n"
                    f"综合分 / 首见 {_structure_text(d, 'sector', t, sid)}\n"
                    f"响应 {peers} 股\n" + ' · '.join(details)).rstrip()
        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 9 and tier:
                return _CLR_NEG if tier in (4, 5) else _CLR_SUS_HI
            if col in (0, 1) and 1 <= global_rk <= 5:
                return _TOP_QCOLORS[global_rk - 1]
            if col == 0:
                return _CLR_MUTED
            if col == 5:
                sus_m = d.get('sustain')
                sus_v = int(sus_m[t, sid]) if sus_m is not None else 0
                return _CLR_SUS_HI if sus_v >= 15 else (_CLR_SUS_MID if sus_v > 0 else _CLR_MUTED)
            if col == 6:
                vr_m = d.get('vol_ratio')
                vr_v = float(vr_m[t, sid]) if vr_m is not None else float('nan')
                if np.isfinite(vr_v):
                    return _CLR_SUS_MID if vr_v <= 0.78 else (_CLR_SUS_HI if vr_v >= 1.35 else _CLR_NEU)
                return _CLR_MUTED
            val_m = None
            if col == 2:
                val_m = self.metric
            elif col == 3:
                val_m = d.get('day_pct')
            elif col == 4:
                val_m = d.get('lift')
            elif col == 10:
                val_m = d.get('flow')
            if val_m is not None:
                v = float(val_m[t, sid])
                if np.isfinite(v):
                    return _CLR_POS if v > 0 else (_CLR_NEG if v < 0 else _CLR_NEU)
            return None

        if col == 0:
            return f'★{global_rk}' if 1 <= global_rk <= 5 else str(index.row() + 1)
        if col == 1:
            return _sector_label(d['sectors'][sid])
        if col == 2:
            v = float(self.metric[t, sid]) if self.metric is not None else float('nan')
            return f'{v:+.2f}' if np.isfinite(v) else '—'
        if col == 3:
            m = d.get('day_pct')
            v = float(m[t, sid]) if m is not None else float('nan')
            return f'{v:+.2f}%' if np.isfinite(v) else '—'
        if col == 4:
            m = d.get('lift')
            v = float(m[t, sid]) if m is not None else float('nan')
            return f'+{v:.2f}%' if np.isfinite(v) else '—'
        if col == 5:
            m = d.get('sustain')
            sv = int(m[t, sid]) if m is not None else 0
            return f'{sv}m' if sv > 0 else '0'
        if col == 6:
            m = d.get('vol_ratio')
            v = float(m[t, sid]) if m is not None else float('nan')
            return f'{v:.2f}x' if np.isfinite(v) else '—'
        if col == 7:
            m = d.get('breadth')
            v = float(m[t, sid]) if m is not None else float('nan')
            return f'{v:.0f}%' if np.isfinite(v) else '—'
        if col == 8:
            return f"{_score_text(d, 'sector_structure', t, sid)} / {_score_text(d, 'sector_timing', t, sid)}"
        if col == 9:
            return SECTOR_TIERS[tier]
        if col == 10:
            value = _metric_value(d, 'flow', t, sid)
            return f'{value:+.2f}' if np.isfinite(value) else '—'
        if col == 11:
            return _sample_amount_text(_sector_sample_amount(d, t, sid))
        return None

    def _water_data(self, sector, role):
        if self.water is None:
            if role == Qt.ItemDataRole.ToolTipRole:
                return f"{self.data_frame['day']} · 未载入可用的前序分钟缓存"
            return '—' if role == Qt.ItemDataRole.DisplayRole else None
        value, reference = self.water.water_at(self.slot, sector)
        if role == Qt.ItemDataRole.DisplayRole:
            return (f'{value:+.2f} 参考' if reference else f'{value:+.2f}') if np.isfinite(value) else '—'
        if role == Qt.ItemDataRole.ForegroundRole:
            if reference or not np.isfinite(value):
                return _CLR_MUTED
            return _CLR_POS if value > 0 else (_CLR_NEG if value < 0 else _CLR_NEU)
        if role == Qt.ItemDataRole.ToolTipRole:
            day = self.data_frame['day']
            if reference:
                source = self.water.water_source(int(self.water.reference_ticks[sector]))
                return f'{day} · 当日板块水位缺样\n历史参考 {source}'
            if not np.isfinite(value):
                return f'{day} · 当日或前序板块水位缺样\n来源：当前截面及历史分钟缓存'
            current = self.water.water_source(self.water.start + self.slot)
            basis = self.water.water_source(int(self.water.basis_ticks[sector]))
            return f'{current}\n累计基准最后来源 {basis}'
        return None


class TideStockModel(QAbstractTableModel):
    """板块成分股明细表：展示现价、当日涨幅、VWAP水尺偏离%、量额。"""

    HEADERS = ('代码', '名称', '现价', '当日%', '水尺%', '采样额', '结构 / 时序', '梯队 / 信号')

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data_frame: Optional[dict] = None
        self.slot = 0
        self.ids = np.array([], dtype=int)
        self.candidate_ids = frozenset()

    def set_frame(self, frame: Optional[dict], slot: int, ids, candidate_ids=()):
        new_ids = np.asarray(ids, dtype=int) if not isinstance(ids, np.ndarray) else ids
        if (
            self.data_frame is not None
            and frame is not None
            and self.data_frame.get('codes') == frame.get('codes')
            and len(self.ids) > 0
            and np.array_equal(self.ids, new_ids)
        ):
            self.data_frame = frame
            self.slot = int(slot)
            self.candidate_ids = frozenset(candidate_ids)
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.ids) - 1, self.columnCount() - 1))
            return
        self.beginResetModel()
        self.data_frame = frame
        self.slot = int(slot)
        self.ids = new_ids
        self.candidate_ids = frozenset(candidate_ids)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.ids)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if role not in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.ForegroundRole,
            Qt.ItemDataRole.TextAlignmentRole,
            Qt.ItemDataRole.ToolTipRole,
        ):
            return None
        if not index.isValid() or self.data_frame is None:
            return None
        k = int(self.ids[index.row()])
        col = index.column()
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter) if col < 2 else int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        d, t = self.data_frame, self.slot
        if role == Qt.ItemDataRole.ToolTipRole:
            tip = _stock_tip(d, t, k)
            return ('板块结构领跑候选；颜色不代表可成交或买入许可\n' + tip) if k in self.candidate_ids else tip
        if role == Qt.ItemDataRole.ForegroundRole:
            if col in (0, 1) and k in self.candidate_ids:
                return QColor('#fbbf24')
            m = d.get('day_pct_stock') if col in (2, 3) else (d.get('vwap_bias_stock') if col == 4 else None)
            if m is not None:
                v = float(m[t, k])
                if np.isfinite(v):
                    return _CLR_POS if v > 0 else (_CLR_NEG if v < 0 else _CLR_NEU)
            return None

        if col == 0:
            return d['codes'][k]
        if col == 1:
            return ('★ ' if k in self.candidate_ids else '') + d['names'][k]
        if col == 2:
            m = d.get('prices')
            px_v = float(m[t, k]) if m is not None else float('nan')
            return f'{px_v:.2f}' if np.isfinite(px_v) else '—'
        if col == 3:
            m = d.get('day_pct_stock')
            dp_v = float(m[t, k]) if m is not None else float('nan')
            return f'{dp_v:+.2f}%' if np.isfinite(dp_v) else '—'
        if col == 4:
            m = d.get('vwap_bias_stock')
            st_v = float(m[t, k]) if m is not None else float('nan')
            return f'{st_v:+.2f}%' if np.isfinite(st_v) else '—'
        if col == 5:
            am_mat = d.get('amounts')
            amt_v = float(am_mat[t, k]) if am_mat is not None and np.isfinite(am_mat[t, k]) else float('nan')
            if np.isfinite(amt_v) and amt_v > 0:
                return f'{amt_v / 1e8:.2f}亿' if amt_v >= 1e8 else f'{amt_v / 1e4:.0f}万'
            vo_mat = d.get('volumes')
            px_mat = d.get('prices')
            vol_v = float(vo_mat[t, k]) if vo_mat is not None and np.isfinite(vo_mat[t, k]) else float('nan')
            px_v = float(px_mat[t, k]) if px_mat is not None and np.isfinite(px_mat[t, k]) else float('nan')
            if np.isfinite(vol_v) and vol_v > 0 and np.isfinite(px_v):
                est = vol_v * px_v
                return f'~{est / 1e8:.1f}亿' if est >= 1e8 else f'~{est / 1e4:.0f}万'
            return '—'
        if col == 6:
            return f"{_score_text(d, 'stock_structure', t, k)} / {_score_text(d, 'stock_timing', t, k)}"
        if col == 7:
            event = signal_at(d, t, d['codes'][k])
            tier = int(_metric_value(d, 'stock_tier', t, k, 0))
            if event and (not tier or event[2] in ('P0_PROTECT', 'VETO')):
                return _tide_signal_label(event)
            base_lbl = STOCK_TIERS[tier]
            a_flags = int(_metric_value(d, 'stock_anomaly_flags', t, k, 0))
            tags = _anomaly_flag_labels(a_flags)
            if tags and tier != 5:
                return f"{base_lbl}·{tags[0]}"
            return base_lbl
        return None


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
            pass


_TIDE_VOICE_ALERT_ENABLED: Optional[bool] = None
_MARKET_TIDE_INSTANCE: Optional["MarketTideDialog"] = None


def is_tide_voice_alert_enabled(config_path: Optional[str] = None) -> bool:
    """查询潮汐 3D 语音报警开关（优先存活窗口控件，其次内存缓存，兜底磁盘持久化，默认开启）。"""
    global _TIDE_VOICE_ALERT_ENABLED
    inst = _MARKET_TIDE_INSTANCE
    if inst is not None:
        try:
            from PyQt6.sip import isdeleted
            if not isdeleted(inst) and hasattr(inst, 'voice_alert_btn'):
                val = bool(inst.voice_alert_btn.isChecked())
                _TIDE_VOICE_ALERT_ENABLED = val
                return val
        except Exception:
            pass
    if config_path is None and _TIDE_VOICE_ALERT_ENABLED is not None:
        return bool(_TIDE_VOICE_ALERT_ENABLED)
    if _load_cfg_node is not None:
        try:
            path = config_path
            if path is None and get_conf_path is not None and get_app_root is not None:
                path = str(get_conf_path('market_tide_ui.json', get_app_root()))
            cfg = _load_cfg_node('market_tide_ui_layout_v1', {}, config_path=path)
            if isinstance(cfg, dict) and 'voice_alert_enabled' in cfg:
                val = bool(cfg.get('voice_alert_enabled', True))
                if config_path is None:
                    _TIDE_VOICE_ALERT_ENABLED = val
                return val
        except Exception:
            pass
    return True


def set_tide_voice_alert_enabled(enabled: bool, config_path: Optional[str] = None) -> None:
    """同步更新潮汐 3D 语音报警内存态、存活 UI 控件与持久化配置。"""
    global _TIDE_VOICE_ALERT_ENABLED
    enabled = bool(enabled)
    _TIDE_VOICE_ALERT_ENABLED = enabled
    inst = _MARKET_TIDE_INSTANCE
    if inst is not None:
        try:
            from PyQt6.sip import isdeleted
            if not isdeleted(inst) and hasattr(inst, 'voice_alert_btn'):
                if inst.voice_alert_btn.isChecked() != enabled:
                    prev_blk = inst.voice_alert_btn.blockSignals(True)
                    try:
                        inst.voice_alert_btn.setChecked(enabled)
                    finally:
                        inst.voice_alert_btn.blockSignals(prev_blk)
                inst._save_ui_layout()
                return
        except Exception:
            pass
    if _save_cfg_nodes is not None:
        try:
            path = config_path
            if path is None and get_conf_path is not None and get_app_root is not None:
                path = str(get_conf_path('market_tide_ui.json', get_app_root()))
            cfg = _load_cfg_node('market_tide_ui_layout_v1', {}, config_path=path) if _load_cfg_node is not None else {}
            payload = dict(cfg) if isinstance(cfg, dict) else {}
            payload['voice_alert_enabled'] = enabled
            _save_cfg_nodes({'market_tide_ui_layout_v1': payload}, config_path=path)
        except Exception:
            pass


class MarketTideDialog(QDialog):
    day_ready = pyqtSignal(str)
    closed = pyqtSignal()
    def __init__(
        self,
        parent=None,
        source: Optional[TideSource] = None,
        df_provider: Optional[Callable[[], Any]] = None,
        link_stock_cb: Optional[Callable[[str, str], Any]] = None,
        detail_stock_cb: Optional[Callable[[str, str], Any]] = None,
        config_storage_path: Optional[str] = None,
        revision_provider: Optional[Callable[[], int]] = None,
        recover_quotes_cb: Optional[Callable[[], Any]] = None,
    ):
        super().__init__(None)
        self._host_ref = parent
        self._df_provider = df_provider
        self._link_stock_cb = link_stock_cb
        self._detail_stock_cb = detail_stock_cb
        self._revision_provider = revision_provider
        self._recover_quotes_cb = recover_quotes_cb
        self._last_ingested_rev: Optional[int] = None
        self._active_read_revision: Optional[int] = None
        self._ipc_refresh_pending = False
        self._last_heartbeat_ts: float = 0.0
        self._rolled_trade_day: str = ''
        self._last_status_sig = None
        self._read_error = ''
        self._last_window_title: str = ''
        if config_storage_path:
            self._config_storage_path = str(config_storage_path)
        elif get_conf_path is not None and get_app_root is not None:
            self._config_storage_path = str(get_conf_path('market_tide_ui.json', get_app_root()))
        else:
            self._config_storage_path = None
        self._closing = False
        self._closing_with_ats = False
        self._layout_restored = False
        self._multiday_alert_seen: Dict[Tuple[str, str], int] = {}
        global _MARKET_TIDE_INSTANCE
        _MARKET_TIDE_INSTANCE = self
        self.anchor_edge = None
        self.normal_geometry: Optional[QRect] = None
        self.is_hidden_state = False
        self.stays_on_top = False
        self._top_restore_dock = None
        self._in_snap_action = False
        self._has_hovered_since_show = False
        self.leave_ticks = 0
        self.pinned_tracks: Dict[int, dict] = {}
        self._activate_message = 0
        if os.name == 'nt':
            try:
                import ctypes
                self._activate_message = ctypes.windll.user32.RegisterWindowMessageW('PyQuant.MarketTide.Activate.v1')
            except Exception:
                self._activate_message = 0

        self.setWindowTitle('全局资金潮汐 · VWAP水平尺 3D 地形与板块轮动雷达')
        self.resize(1360, 800)
        self.setStyleSheet(_DARK_QSS)

        self.source = source or TideSource(reuse_snapshot_buffers=True, enable_tdx=True)
        self._live_water_history = LiveWaterHistory(self.source, self)
        self._live_water_history.changed.connect(self._refresh_live_water)
        self.result = _Result()
        self.result.ready.connect(self._received)
        self.busy = False
        self.frame: Optional[dict] = None
        self._multiday_dialog = None
        self._stock_catch_window = None
        self._multiday_pending = None
        self._multiday_linked = False
        self._multiday_prefetching = False
        self._multiday_prefetched = None
        self._pending_prune_day_models = False
        self.epoch = 0
        self.active_request = 0

        # 排序与快捷视图状态
        self._sector_preset = 'all'  # 'all' | 'hot' | 'lift' | 'shrink' | 'trough' | ''
        self._sector_sort_col = 8
        self._sector_sort_desc = True
        self._stock_sort_col = 6
        self._stock_sort_desc = True
        self._last_table_sync_ts = 0.0
        self._last_sector_sig = None
        self._last_stock_sig = None
        self._selected_stock_code: str = ''
        self._pending_scroll_to_selected: bool = False
        self._preview_stock_code: str = ''
        self._overlay_stock_codes: List[str] = []
        self._tide_favorite_codes: List[str] = []
        self._located_stock_code = ''
        self._stock_press_preview: Optional[Tuple[str, str]] = None
        self._stock_double_click_code: str = ''
        self._syncing_table_sel: bool = False
        self._double_size_active: bool = False
        self._double_size_orig_rect: Optional[QRect] = None

        # 顶部控制条（完整展示日期不截断）
        self.day = QComboBox()
        self.day.setMinimumWidth(118)
        self.day.addItem('最新交易日', '')
        self.multi_day_btn = QPushButton('多日回放')
        self.multi_day_btn.setToolTip('选择起始交易日，打开只读多日回放')

        self.metric_box = QComboBox()
        self.metric_box.addItem('VWAP水平尺', 'vwap_bias')
        self.metric_box.addItem('当日潮汐%', 'tide_level')
        self.metric_box.addItem('低洼弹升%', 'lift')
        self.metric_box.addItem('5m 动能', 'heat_smooth')
        self.metric_box.setToolTip('水尺=(现价/模型均价-1)×100%；模型均价可能含采样估算或降级均价。'
                                   '5m 动能按交易分钟计算，午后须有新报价；回落不等于板块下跌。')
        self.metric_box.addItem('量价方向（代理）', 'flow')

        self.style_box = QComboBox()
        self.style_box.addItem('热力地形', 'surface')
        self.style_box.addItem('霓虹波浪', 'wave')
        self.style_box.addItem('板块平面', 'flat')

        self.kind_filter = QComboBox()
        self.kind_filter.addItem('全部板块', 'all')
        self.kind_filter.addItem('仅行业', 'industry')
        self.kind_filter.addItem('仅概念', 'concept')

        self.follow = QPushButton('跟随最新')
        self.follow.setCheckable(True)
        self.follow.setChecked(True)
        self.play = QPushButton('播放')
        self.play.setCheckable(True)
        self.double_size_btn = QPushButton('2x')
        self.double_size_btn.setCheckable(True)
        self.double_size_btn.setMaximumWidth(38)
        self.double_size_btn.setToolTip('切换双倍/自适应放大窗口（快捷键 X，不持久化，再次点击或按 X 恢复原大小）')
        self.double_size_btn.toggled.connect(self._toggle_double_size)

        self.clock = QLabel('—')
        self.clock.setMinimumWidth(52)
        f_clk = QFont('Consolas', 12, QFont.Weight.Bold)
        self.clock.setFont(f_clk)
        self.clock.setStyleSheet('color: #38bdf8; padding: 0 4px;')

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)

        self.plot = TidePlot()
        # 悬浮可拖动/可折叠的 V3 潮汐捕手挂在 3D 画布之上，释放 100% 地形视野高度
        self.catch_strip = TideCatchStrip(self.plot)
        self.catch_strip.setToolTip('捕手按结构、时序及个股异动选席；高热按当前水尺排序。点击右侧“捕手”可对齐席位。')
        self.catch_strip.move(10, 10)
        self.catch_strip.raise_()

        self.sector = QComboBox()
        self.status = QLabel()
        self.status.setStyleSheet('color: #8bb4cc; font-size: 8.5pt; padding: 2px 4px;')
        self.status.setWordWrap(True)

        # 右侧面板：上为 Top 5 置顶全板块表 + 快捷胶囊筛选 + 自动列；下为选中板块汇总 + 标记 + 成分股明细
        self.top = TideSectorModel(self)
        self.stocks = TideStockModel(self)

        side = QWidget()
        right = QVBoxLayout(side)
        right.setContentsMargins(4, 0, 0, 0)
        right.setSpacing(6)

        preset_bar = QHBoxLayout()
        preset_bar.setSpacing(4)
        self._preset_btns = {}
        for key, label in (
            ('all', '结构领跑'),
            ('catch', '捕手'),
            ('hot', '🔥高热'),
            ('lift', '🌊弹升'),
            ('shrink', '💧缩量'),
            ('trough', '📉低洼'),
        ):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setChecked(key == 'all')
            btn.clicked.connect(lambda _chk, k=key: self._set_sector_preset(k))
            preset_bar.addWidget(btn)
            self._preset_btns[key] = btn
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText('搜板块…')
        self.search_edit.setMaximumWidth(96)
        self.search_edit.textChanged.connect(lambda _text: self._redraw_from_top(self.top_view))
        preset_bar.addWidget(self.search_edit)
        self.auto_col_btn = QPushButton('自动列')
        self.auto_col_btn.setMaximumWidth(58)
        self.auto_col_btn.clicked.connect(lambda: self._auto_fit_tables(save=True))
        preset_bar.addWidget(self.auto_col_btn)
        right.addLayout(preset_bar)
        self._sector_replay_status = QLabel()
        self._sector_replay_status.setStyleSheet('color: #e4be7a;')
        self._sector_replay_status.hide()
        right.addWidget(self._sector_replay_status)
        self._live_water_status = QLabel()
        self._live_water_status.setWordWrap(True)
        self._live_water_status.setStyleSheet('color: #8ed2e8;')
        self._live_water_status.hide()
        right.addWidget(self._live_water_status)

        self._sector_default_widths = [32, 104, 48, 49, 49, 44, 46, 46, 82, 72, 70, 70, 86]
        self._stock_default_widths = [56, 70, 52, 55, 52, 65, 82, 76]
        self._show_auxiliary_columns = False

        self.top_view = QTableView()
        self.top_view.setModel(self.top)
        self.top_view.setWordWrap(False)
        self.top_view.setAlternatingRowColors(True)
        self.top_view.verticalHeader().hide()
        self.top_view.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.top_view.verticalHeader().setDefaultSectionSize(24)
        self.top_view.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.top_view.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.top_view.horizontalHeader().setStretchLastSection(True)
        self.top_view.horizontalHeader().sectionClicked.connect(self._on_sector_header_clicked)
        self.top_view.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.top_view.horizontalHeader().customContextMenuRequested.connect(lambda pos: self._show_header_menu(self.top_view, pos))
        for col, w_px in enumerate(self._sector_default_widths):
            self.top_view.setColumnWidth(col, w_px)
        right.addWidget(self.top_view, 5)

        sec_hdr = QHBoxLayout()
        sec_hdr.addWidget(self.sector, 2)
        self.sector_summary = QLabel('点击山峰/低洼或列表行查看成分股')
        self.sector_summary.setStyleSheet('color: #7dd3fc; font-size: 8.5pt;')
        sec_hdr.addWidget(self.sector_summary, 3)
        self.stock_lookup = QLineEdit()
        self.stock_lookup.setPlaceholderText('代码 / 回车')
        self.stock_lookup.setToolTip('输入代码后回车定位。右键粘贴剪贴板代码并定位。')
        self.stock_lookup.setMaximumWidth(96)
        self.stock_lookup.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.stock_lookup.customContextMenuRequested.connect(self._paste_stock_lookup)
        self.stock_lookup.returnPressed.connect(self._locate_stock_code)
        self.stock_lookup.textChanged.connect(self._update_tide_favorite_button)
        sec_hdr.addWidget(self.stock_lookup)
        self.tide_favorite_btn = QPushButton('重点')
        self.tide_favorite_btn.setCheckable(True)
        self.tide_favorite_btn.setEnabled(False)
        self.tide_favorite_btn.setMaximumWidth(54)
        self.tide_favorite_btn.clicked.connect(self._toggle_lookup_favorite)
        sec_hdr.addWidget(self.tide_favorite_btn)
        self.pin_cur_btn = QPushButton('📌标记')
        self.pin_cur_btn.setMaximumWidth(64)
        self.pin_cur_btn.clicked.connect(self._toggle_pin_current)
        sec_hdr.addWidget(self.pin_cur_btn)
        self.detail_btn = QPushButton('个股详情')
        self.detail_btn.setMaximumWidth(68)
        self.detail_btn.clicked.connect(self._on_detail_button_clicked)
        sec_hdr.addWidget(self.detail_btn)
        right.addLayout(sec_hdr)

        self.stocks_view = QTableView()
        self.stocks_view.setModel(self.stocks)
        self.stocks_view.setWordWrap(False)
        self.stocks_view.setAlternatingRowColors(True)
        self.stocks_view.verticalHeader().hide()
        self.stocks_view.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.stocks_view.verticalHeader().setDefaultSectionSize(24)
        self.stocks_view.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.stocks_view.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.stocks_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.stocks_view.setToolTip('单击切换走势预览并联动；双击保留一条叠加走势')
        self.stocks_view.horizontalHeader().setStretchLastSection(True)
        self.stocks_view.horizontalHeader().sectionClicked.connect(self._on_stock_header_clicked)
        self.stocks_view.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.stocks_view.horizontalHeader().customContextMenuRequested.connect(lambda pos: self._show_header_menu(self.stocks_view, pos))
        for col, w_px in enumerate(self._stock_default_widths):
            self.stocks_view.setColumnWidth(col, w_px)
        right.addWidget(self.stocks_view, 4)

        # 绑定列宽跨会话持久化
        if _setup_hdr_persist is not None:
            _setup_hdr_persist(
                self.top_view,
                'market_tide_sector_header_v1',
                default_widths=self._sector_default_widths,
                max_widths={0: 54, 1: 260},
                storage_path=self._config_storage_path,
                save_on_change=True,
            )
            _setup_hdr_persist(
                self.stocks_view,
                'market_tide_stock_header_v1',
                default_widths=self._stock_default_widths,
                max_widths={0: 88, 1: 160},
                storage_path=self._config_storage_path,
                save_on_change=True,
            )

        self.top_view.clicked.connect(self._on_sector_row_clicked)
        self.top_view.selectionModel().currentRowChanged.connect(self._on_sector_current_changed)
        self.stocks_view.viewport().installEventFilter(self)
        self.stocks_view.installEventFilter(self)
        self.stocks_view.clicked.connect(self._on_stock_clicked)
        self.stocks_view.doubleClicked.connect(self._on_stock_double_clicked)
        self.stocks_view.customContextMenuRequested.connect(self._show_stock_context_menu)
        self.stocks_view.selectionModel().currentRowChanged.connect(self._on_stock_current_changed)
        self.plot.picked.connect(self._select_sector_by_id)
        self.plot.stock_picked.connect(self._on_plot_stock_picked)
        self.plot.stock_leader_picked.connect(self._on_plot_stock_leader_picked)
        self.plot.stock_double_picked.connect(self._on_plot_stock_double_picked)
        self.plot.tide_favorite_toggled.connect(self._toggle_tide_favorite)
        self.plot.camera_changed.connect(lambda *_a: self._schedule_save_layout())
        self.plot.view_presets_changed.connect(lambda *_a: self._save_ui_layout())
        self.plot.clear_stock_overlay_requested.connect(self._on_clear_stock_overlay)
        self.plot.stock_overlay_removed.connect(self._on_stock_overlay_removed)
        self.plot.reset_catch_pos_requested.connect(self._on_reset_catch_pos)
        self.plot.flat_stock_overlay.geometry_changed.connect(lambda *_a: self._schedule_save_layout())
        self.plot.double_size_requested.connect(self.double_size_btn.toggle)
        self.catch_strip.sector_clicked.connect(self._select_sector_by_id)
        self.catch_strip.stock_detail_requested.connect(self._emit_detail_stock)
        self.catch_strip.lead_clicked.connect(self._on_catch_lead_clicked)
        self.catch_strip.pin_toggled.connect(self._toggle_pin_from_item)
        self.catch_strip.filter_pinned_toggled.connect(self._on_filter_pinned_toggled)
        self.catch_strip.clear_pins_requested.connect(self._on_clear_pins)
        self.catch_strip.geometry_changed.connect(lambda *_a: self._save_ui_layout())

        self.split = QSplitter()
        self.split.addWidget(self.plot)
        self.split.addWidget(side)
        self.split.setSizes([740, 610])
        self.split.splitterMoved.connect(lambda *_a: self._schedule_save_layout())
        split = self.split

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.live_water_btn = QPushButton('历史水位')
        self.live_water_btn.setCheckable(True)
        self.live_water_btn.setToolTip('叠加所选前序交易日的连续水位。雷达保留当日列，VWAP 或当日潮汐视图显示叠加曲面。')
        self.live_water_btn.toggled.connect(self._on_live_water_toggled)
        self.live_water_days_box = QComboBox()
        for days in range(1, LIVE_WATER_MAX_DAYS + 1):
            self.live_water_days_box.addItem(f'{days} 交易日', days)
        self.live_water_days_box.setCurrentIndex(self.live_water_days_box.findData(LIVE_WATER_DEFAULT_DAYS))
        self.live_water_days_box.setToolTip('按系统交易日历向前计数，跳过非交易日，当前交易日另计。')
        self.live_water_days_box.currentIndexChanged.connect(self._on_live_water_days_changed)
        self.stock_catch_btn = QPushButton('个股捕手')
        self.stock_catch_btn.setToolTip('打开全市场个股 Top 10 和独立观察信号池，跟随当前实盘或回放游标。')
        self.stock_catch_btn.clicked.connect(self._open_stock_catch)
        self.voice_alert_btn = QPushButton('语音报警')
        self.voice_alert_btn.setCheckable(True)
        self.voice_alert_btn.setChecked(True)
        self.voice_alert_btn.setToolTip('开启/关闭潮汐 3D 语音报警（默认开启，持久化保存；关闭后仅保留静默弹窗）')
        self.voice_alert_btn.toggled.connect(self._on_voice_alert_toggled)
        for widget in (self.day, self.multi_day_btn, self.metric_box, self.style_box, self.kind_filter,
                       self.live_water_btn, self.live_water_days_box, self.stock_catch_btn,
                       self.voice_alert_btn, self.follow, self.play, self.double_size_btn, self.slider, self.clock):
            bar.addWidget(widget)
        self.top_view.setColumnHidden(self.top.WATER_COLUMN, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(6)
        layout.addLayout(bar)
        layout.addWidget(split, 1)
        layout.addWidget(self.status)

        self.timer = QTimer(self)
        self.timer.setInterval(3000)
        self.timer.timeout.connect(self.refresh)
        self._ipc_debounce_timer = QTimer(self)
        self._ipc_debounce_timer.setSingleShot(True)
        self._ipc_debounce_timer.setInterval(150)
        self._ipc_debounce_timer.timeout.connect(self.refresh)
        self.animation = QTimer(self)
        self.animation.setInterval(250)
        self.animation.timeout.connect(self._step)

        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title='全局潮汐 3D',
            accent_color='#38bdf8',
            margin=35,
            allow_bottom=True,
            min_width=960,
            min_height=640,
            on_state_saved=self._schedule_save_layout,
            on_status_message=self._on_magnetic_status,
        )
        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.timeout.connect(self._on_snap_timer_timeout)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._on_hover_timer_timeout)
        from ats.ui.styles import bind_top_shortcut
        bind_top_shortcut(self, self._toggle_stay_on_top)

        self.day.currentIndexChanged.connect(self._day_changed)
        self.multi_day_btn.clicked.connect(self._open_multiday)
        self.metric_box.currentIndexChanged.connect(self._draw)
        self.metric_box.currentIndexChanged.connect(self._sync_metric_to_multiday)
        self.metric_box.currentIndexChanged.connect(lambda *_a: self._schedule_save_layout())
        self.style_box.currentIndexChanged.connect(self._draw)
        self.style_box.currentIndexChanged.connect(lambda *_a: self._schedule_save_layout())
        self.kind_filter.currentIndexChanged.connect(self._kind_filter_changed)
        self.kind_filter.currentIndexChanged.connect(lambda *_a: self._schedule_save_layout())
        self.follow.toggled.connect(self._follow)
        self.play.toggled.connect(self._play)
        self.slider.sliderPressed.connect(self.plot.begin_lod_interaction)
        self.slider.sliderReleased.connect(self.plot._finish_lod_interaction)
        self.slider.valueChanged.connect(self._draw)
        self.slider.actionTriggered.connect(self._on_slider_action)
        self.plot.lod_finished.connect(self._on_lod_finished)
        self.sector.currentIndexChanged.connect(lambda _index: self._redraw_from_top(self.stocks_view))

    def is_voice_alert_enabled(self) -> bool:
        return bool(self.voice_alert_btn.isChecked())

    def _on_voice_alert_toggled(self, checked: bool):
        global _TIDE_VOICE_ALERT_ENABLED
        _TIDE_VOICE_ALERT_ENABLED = bool(checked)
        self._save_ui_layout()
        self.status.setText(f"潮汐 3D 语音报警已{'开启' if checked else '关闭（仅保留静默弹窗）'}")

    def _on_lod_finished(self):
        self._draw()
        if getattr(self, '_refresh_pending_after_lod', False):
            self._refresh_pending_after_lod = False
            self.refresh()

    def _on_slider_action(self, _action):
        self.follow.setChecked(False)
        self.plot.begin_lod_interaction()

    def _set_sector_preset(self, preset: str):
        self._sector_preset = preset
        for k, btn in self._preset_btns.items():
            btn.blockSignals(True)
            btn.setChecked(k == preset)
            btn.blockSignals(False)
        if preset == 'hot':
            self._sector_sort_col, self._sector_sort_desc = 2, True
        elif preset == 'lift':
            self._sector_sort_col, self._sector_sort_desc = 4, True
        elif preset == 'shrink':
            self._sector_sort_col, self._sector_sort_desc = 6, False
        elif preset == 'trough':
            self._sector_sort_col, self._sector_sort_desc = 2, False
        else:
            self._sector_sort_col, self._sector_sort_desc = 8, True
        self._redraw_from_top(self.top_view)

    def _on_sector_header_clicked(self, col: int):
        if col == self.top.WATER_COLUMN:
            return
        if col == 0:
            self._set_sector_preset('all')
            return
        # 点击任意列头排序时取消胶囊激活态，避免状态按钮与排序结果错位
        self._sector_preset = ''
        for btn in self._preset_btns.values():
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)
        if self._sector_sort_col == col:
            self._sector_sort_desc = not self._sector_sort_desc
        else:
            self._sector_sort_col = col
            self._sector_sort_desc = col != 6
        self._redraw_from_top(self.top_view)

    def _on_stock_header_clicked(self, col: int):
        if self._stock_sort_col == col:
            self._stock_sort_desc = not self._stock_sort_desc
        else:
            self._stock_sort_col = col
            self._stock_sort_desc = col >= 2
        # 重新排序后取消右侧代码选中锁定并回到顶部，不再跟踪定位旧代码
        self._clear_stock_selection_lock(clear_preview=False)
        self._redraw_from_top(self.stocks_view)

    def _redraw_from_top(self, table):
        if table is self.top_view:
            col, desc = self._sector_sort_col, self._sector_sort_desc
        else:
            col, desc = self._stock_sort_col, self._stock_sort_desc
        header = table.horizontalHeader()
        header.setSortIndicator(col, Qt.SortOrder.DescendingOrder if desc else Qt.SortOrder.AscendingOrder)
        header.setSortIndicatorShown(True)
        self._apply_column_policy()
        keep_scroll = bool(table is self.stocks_view and self._pending_scroll_to_selected)
        self._draw(force_tables=True)
        if not keep_scroll:
            table.scrollToTop()

    def _on_sector_row_clicked(self, index: QModelIndex):
        if self.top.data_frame is not self.frame or not index.isValid() or not (0 <= index.row() < len(self.top.rows)):
            return
        sid, _rk = self.top.rows[index.row()]
        self._select_sector_by_id(sid)

    def _on_sector_current_changed(self, current: QModelIndex, _prev: QModelIndex):
        if self._syncing_table_sel:
            return
        self._on_sector_row_clicked(current)

    def _select_sector_by_id(self, sector_idx: int):
        idx = self.sector.findData(int(sector_idx))
        if idx >= 0:
            self.sector.setCurrentIndex(idx)
            for row, (sid, _) in enumerate(self.top.rows):
                if sid == int(sector_idx):
                    index = self.top.index(row, 0)
                    self.top_view.selectionModel().setCurrentIndex(index, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
                    self.top_view.scrollTo(index)
                    break

    def _emit_link_stock(self, code: str, name: str, *, force: bool = False):
        cb = self._link_stock_cb
        if cb is None and self._host_ref is not None and hasattr(self._host_ref, 'link_stock'):
            cb = self._host_ref.link_stock
        if cb is not None:
            try:
                if force:
                    try:
                        cb(code, name, force=True)
                    except TypeError:
                        cb(code, name)
                else:
                    cb(code, name)
            except Exception as exc:
                log.debug('联动切股失败: %s', exc)

    def _emit_detail_stock(self, code: str, name: str):
        cb = self._detail_stock_cb
        if cb is None and self._host_ref is not None and hasattr(self._host_ref, 'on_stock_clicked'):
            cb = self._host_ref.on_stock_clicked
        if cb is None:
            self._emit_link_stock(code, name)
            return
        try:
            cb(code, name)
        except Exception as exc:
            log.debug('打开个股详情失败，回退联动: %s', exc)
            self._emit_link_stock(code, name)

    def _clear_stock_selection_lock(self, *, clear_preview: bool = True):
        self._selected_stock_code = ''
        self._located_stock_code = ''
        self._pending_scroll_to_selected = False
        if clear_preview:
            self._preview_stock_code = ''
            self._sync_plot_overlays(self.frame)
        self._syncing_table_sel = True
        try:
            self.stocks_view.clearSelection()
            self.stocks_view.selectionModel().setCurrentIndex(QModelIndex(), QItemSelectionModel.SelectionFlag.NoUpdate)
        finally:
            self._syncing_table_sel = False
        self._update_tide_favorite_button()

    def _select_stock_in_view(self, code: str, *, scroll: bool = False) -> bool:
        if self.frame is None or self.stocks.data_frame is not self.frame or not code or not len(self.stocks.ids):
            return False
        codes_arr = self.frame.get('codes') or ()
        for r_i, sk in enumerate(self.stocks.ids.tolist()):
            if str(codes_arr[int(sk)]) == code:
                idx_st = self.stocks.index(r_i, 0)
                self._syncing_table_sel = True
                try:
                    self.stocks_view.selectionModel().setCurrentIndex(
                        idx_st,
                        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                    )
                finally:
                    self._syncing_table_sel = False
                if scroll:
                    self.stocks_view.scrollTo(idx_st, QTableView.ScrollHint.PositionAtCenter)
                return True
        return False

    def _on_catch_lead_clicked(self, sid: int, code: str, name: str, *, force_link: bool = False):
        code_str = str(code or '')
        if not code_str:
            return
        self._selected_stock_code = code_str
        self._preview_stock_code = code_str
        self._pending_scroll_to_selected = True
        codes_arr = (self.frame or {}).get('codes') or ()
        in_current = any(str(codes_arr[int(k)]) == code_str for k in self.stocks.ids.tolist()) if len(self.stocks.ids) else False
        if not in_current and sid >= 0:
            self._select_sector_by_id(sid)
        else:
            if self._select_stock_in_view(code_str, scroll=True):
                self._pending_scroll_to_selected = False
            self._sync_plot_overlays(self.frame)
        self._emit_link_stock(code_str, name, force=force_link)

    def locate_stock_in_table(self, code: str, auto_popup: bool = False, reason: str = ""):
        """AlertNotifier 点击跳转协议：在潮汐 3D 中定位板块与个股，并联动 TDX。"""
        d = self.frame
        reason_str = str(reason or '')
        if d and d.get('sectors') and ('新主线:' in reason_str or '板块轮转' in reason_str):
            import re as _re
            m = _re.search(r'新主线:([^|\s]+)', reason_str)
            if m:
                target_sec = m.group(1).strip()
                sec_list = d['sectors']
                sec_idx = next((i for i, s in enumerate(sec_list) if str(s).strip() == target_sec), -1)
                if sec_idx >= 0:
                    self._select_sector_by_id(sec_idx)
        code_str = str(code or '').strip().zfill(6)
        if not code_str:
            return
        if not d or not d.get('codes'):
            self._emit_link_stock(code_str, code_str, force=True)
            return
        codes = d['codes']
        try:
            stock_idx = next(i for i, c in enumerate(codes) if str(c).strip().zfill(6) == code_str)
        except StopIteration:
            self._emit_link_stock(code_str, code_str, force=True)
            return
        name = str((d.get('names') or ())[stock_idx] if stock_idx < len(d.get('names') or ()) else code_str)
        current = self.sector.currentData()
        candidates = [sid for sid, group in enumerate(d.get('groups') or ()) if stock_idx in group]
        sid = int(current) if current in candidates else next(
            (s for s in self.plot.highlighted_sector_ids if s in candidates),
            candidates[0] if candidates else -1,
        )
        self._on_catch_lead_clicked(sid, code_str, name, force_link=True)

    def _on_plot_stock_picked(self, stock_idx: int):
        d = self.frame
        if not d or not 0 <= stock_idx < len(d['codes']):
            return
        code = str(d['codes'][stock_idx])
        current = self.sector.currentData()
        candidates = [sid for sid, group in enumerate(d['groups']) if stock_idx in group]
        sid = int(current) if current in candidates else next(
            (s for s in self.plot.highlighted_sector_ids if s in candidates), candidates[0] if candidates else -1)
        self._selected_stock_code = self._preview_stock_code = code
        self._pending_scroll_to_selected = True
        if sid >= 0 and current != sid:
            self._select_sector_by_id(sid)
        if self._select_stock_in_view(code, scroll=True):
            self._pending_scroll_to_selected = False
        self._sync_plot_overlays(d)

    def _on_plot_stock_leader_picked(self, stock_idx: int):
        d = self.frame
        if not d or not 0 <= stock_idx < len(d.get('codes') or ()):
            return
        self._on_plot_stock_picked(stock_idx)
        names = d.get('names') or ()
        name = str(names[stock_idx]) if stock_idx < len(names) and names[stock_idx] else str(d['codes'][stock_idx])
        self._emit_link_stock(str(d['codes'][stock_idx]), name)

    def _on_plot_stock_double_picked(self, stock_idx: int):
        self._on_plot_stock_picked(stock_idx)
        index = self.stocks_view.currentIndex()
        if index.isValid():
            self._on_stock_double_clicked(index)

    def eventFilter(self, watched, event):
        view = getattr(self, 'stocks_view', None)
        stock_catch = getattr(self, '_stock_catch_window', None)
        if stock_catch is not None and watched in (stock_catch.view, stock_catch.view.viewport()):
            view = stock_catch.view
        if view is not None and watched is view and event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self._clear_stock_selection_lock()
            event.accept()
            return True
        if view is not None and watched is view.viewport() and event.type() in (
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
        ) and event.button() == Qt.MouseButton.LeftButton:
            target = self._stock_context_row(view.indexAt(event.position().toPoint()), view)
            code = target[1] if target else ''
            if event.type() == QEvent.Type.MouseButtonPress:
                self._stock_double_click_code = ''
                self._stock_press_preview = (code, self._preview_stock_code)
                if not code:
                    self._clear_stock_selection_lock()
            else:
                # Qt 已派发双击的第一下单击，恢复这次手势之前的预览。
                if code and self._stock_press_preview and self._stock_press_preview[0] == code:
                    self._preview_stock_code = self._stock_press_preview[1]
                self._stock_double_click_code = code
                self._stock_press_preview = None
        return super().eventFilter(watched, event)

    def _on_stock_clicked(self, index: QModelIndex, view=None):
        target = self._stock_context_row(index, view)
        if target is None:
            return
        _, code, name = target
        if self.stock_lookup.text() and self.stock_lookup.text() != code:
            self.stock_lookup.clear()
        if code != self._located_stock_code:
            self._located_stock_code = ''
        self._selected_stock_code = code
        if code != self._stock_double_click_code:
            self._stock_double_click_code = ''
            if code != self._preview_stock_code:
                self._preview_stock_code = code
                self._sync_plot_overlays()
        self._update_tide_favorite_button()
        if view is not None:
            self._located_stock_code = code
            self._pending_scroll_to_selected = True
            sc_win = getattr(self, '_stock_catch_window', None)
            self._draw(force_tables=True, skip_stock_catch=(sc_win is not None and view is getattr(sc_win, 'view', None)))
        self._emit_link_stock(code, name)

    def _on_stock_current_changed(self, current: QModelIndex, _prev: QModelIndex = None, view=None):
        if self._syncing_table_sel:
            return
        self._on_stock_clicked(current, view)

    def _on_clear_stock_overlay(self):
        self._selected_stock_code = ''
        self._preview_stock_code = ''
        self._overlay_stock_codes.clear()
        self._stock_press_preview = None
        self._stock_double_click_code = ''
        self._sync_plot_overlays()
        self._syncing_table_sel = True
        try:
            self.stocks_view.clearSelection()
        finally:
            self._syncing_table_sel = False

    def _on_reset_catch_pos(self):
        self.catch_strip.set_collapsed(False, emit_sig=False)
        self.catch_strip.move(10, 10)
        self.catch_strip.clamp_to_parent()
        self._save_ui_layout()

    def _on_stock_double_clicked(self, index: QModelIndex, view=None):
        target = self._stock_context_row(index, view)
        if target is None:
            return
        _, code, name = target
        self._selected_stock_code = code
        if code not in self._overlay_stock_codes:
            self._overlay_stock_codes.append(code)
        self._sync_plot_overlays(self.frame)
        if view is not None:
            self._located_stock_code = code
            self._pending_scroll_to_selected = True
            sc_win = getattr(self, '_stock_catch_window', None)
            self._draw(force_tables=True, skip_stock_catch=(sc_win is not None and view is getattr(sc_win, 'view', None)))
        self.status.setText(f'已保留 {code} · 叠加 {len(self._overlay_stock_codes)} 条')

        stock_catch = getattr(self, '_stock_catch_window', None)
        if (
            view is not None
            and stock_catch is not None
            and view is getattr(stock_catch, 'view', None)
            and (
                (hasattr(stock_catch, 'v3_pendulum_button') and stock_catch.v3_pendulum_button.isChecked())
                or (hasattr(stock_catch, 'exhaustion_sprint_button') and stock_catch.exhaustion_sprint_button.isChecked())
                or (hasattr(stock_catch, 'main_uptrend_button') and stock_catch.main_uptrend_button.isChecked())
            )
        ):
            model = view.model()
            rows = getattr(model, 'opportunity_rows', None) or ()
            siblings = []
            for r in rows:
                if not isinstance(r, dict):
                    continue
                rc = str(r.get('code') or '').strip().zfill(6)
                if not rc:
                    continue
                siblings.append({
                    'code': rc,
                    'name': str(r.get('name') or rc),
                    'v3_context': {
                        'source': 'catcher_v3',
                        'row_rec': dict(r),
                        'day': str((self.frame or {}).get('day', '') or ''),
                        'slot': int(self.slider.value()) if hasattr(self, 'slider') else -1,
                    },
                })
            row_i = index.row()
            row_rec = dict(rows[row_i]) if 0 <= row_i < len(rows) and isinstance(rows[row_i], dict) else None
            self._open_follow_multiperiod_view(
                code,
                name,
                row_rec=row_rec,
                sibling_items=siblings,
                current_idx=row_i,
            )

    def _open_follow_multiperiod_view(
        self,
        code: str,
        name: str = '',
        *,
        row_rec: Optional[dict] = None,
        sibling_items: Optional[list] = None,
        current_idx: int = 0,
    ):
        from ats.ui.follow_strategy_manager_dialog import get_shared_follow_multiperiod_preview
        v3_info = {}
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            v3_info = CatcherAlignmentEngine.get_instance().get_stock_v3_info(code) or {}
        except Exception:
            v3_info = {}
        dlg = get_shared_follow_multiperiod_preview(
            host=self._host_ref,
            on_locate_tide=self._jump_to_v3_replay,
        )
        self._follow_preview_dialog = dlg
        cur_day = str((self.frame or {}).get('day', '') or '')
        cur_slot = int(self.slider.value()) if hasattr(self, 'slider') else -1
        ctx = {
            'source': 'catcher_v3',
            'row_rec': dict(row_rec) if isinstance(row_rec, dict) else {},
            'v3_info': dict(v3_info) if isinstance(v3_info, dict) else {},
            'day': cur_day,
            'slot': cur_slot,
        }
        dlg.inspect_stock(
            code,
            name,
            v3_context=ctx,
            sibling_items=sibling_items,
            current_idx=current_idx,
            period_mode=None,
        )
        return dlg

    def _sync_plot_overlays(self, frame: Optional[dict] = None):
        frame = frame or self.frame
        self.plot._tide_favorite_codes = set(self._tide_favorite_codes)
        if frame is None:
            self.plot.set_selected_stocks((), pinned_codes=())
            return
        code_to_idx = {str(code): i for i, code in enumerate(frame.get('codes') or ())}
        pinned = (*self._tide_favorite_codes, *self._overlay_stock_codes)
        codes = (*pinned, self._preview_stock_code)
        stock_ids = [code_to_idx[code] for code in dict.fromkeys(codes) if code in code_to_idx]
        focus_code = self._preview_stock_code or self._selected_stock_code
        focus_id = code_to_idx.get(focus_code, -1)
        self.plot.set_selected_stocks(stock_ids, pinned_codes=pinned, focus_stock=focus_id)

    @staticmethod
    def _parse_lookup_code(text):
        codes = list(dict.fromkeys(_STOCK_CODE_PATTERN.findall(text)))
        return codes[0] if len(codes) == 1 else ''

    def _paste_stock_lookup(self):
        code = self._parse_lookup_code(QApplication.clipboard().text())
        if not code:
            self.status.setText('剪贴板需包含一个六位股票代码')
            return
        self.stock_lookup.setText(code)
        self._locate_stock_code()

    def _locate_stock_code(self):
        code = self._parse_lookup_code(self.stock_lookup.text())
        if not code:
            self.status.setText('请输入一个六位股票代码')
            return
        frame = self.frame or {}
        if code not in (frame.get('codes') or ()):
            self.status.setText(f"{code} · {frame.get('day', '当前')}潮汐名册未覆盖")
            return
        self.stock_lookup.setText(code)
        self._located_stock_code = self._selected_stock_code = self._preview_stock_code = code
        self._pending_scroll_to_selected = True
        self._draw(force_tables=True)
        self._update_tide_favorite_button()

    def _favorite_target(self):
        text = self.stock_lookup.text().strip()
        return self._parse_lookup_code(text) if text else self._selected_stock_code

    def _update_tide_favorite_button(self):
        code = self._favorite_target()
        focused = code in self._tide_favorite_codes
        self.tide_favorite_btn.setChecked(focused)
        available = code in ((self.frame or {}).get('codes') or ())
        self.tide_favorite_btn.setEnabled(bool(focused or available))
        tip = '取消潮汐重点关注' if focused else '设为潮汐重点关注'
        if focused and not available and self.frame:
            tip += f"\n{self.frame['day']} · 当日潮汐名册未覆盖 {code}"
        self.tide_favorite_btn.setToolTip(tip)

    def _toggle_lookup_favorite(self):
        self._toggle_tide_favorite(self._favorite_target())

    def _load_tide_favorites(self):
        if _load_cfg_node is None:
            return
        saved = _load_cfg_node(_TIDE_FAVORITES_NODE, {}, config_path=self._config_storage_path)
        if isinstance(saved, dict):
            self._tide_favorite_codes = [code for code, selected in saved.items()
                                         if selected is True and _STOCK_CODE_PATTERN.fullmatch(code)]

    def _toggle_tide_favorite(self, code):
        if not code:
            self._update_tide_favorite_button()
            return
        enabled = code not in self._tide_favorite_codes
        if (_save_cfg_nested is None or self._config_storage_path is None
                or not _save_cfg_nested(_TIDE_FAVORITES_NODE, {code: enabled}, self._config_storage_path)):
            self.status.setText(f'{code} · 潮汐重点关注保存失败')
            self._update_tide_favorite_button()
            return
        self._load_tide_favorites()
        if not enabled:
            self._overlay_stock_codes = [item for item in self._overlay_stock_codes if item != code]
            if self._preview_stock_code == code:
                self._preview_stock_code = ''
        self._sync_plot_overlays()
        self._update_tide_favorite_button()
        if self._stock_catch_window is not None:
            self._stock_catch_window.model.set_favorites(self._tide_favorite_codes)
            self._stock_catch_window.update_favorite_button()
        self.status.setText(f"{code} · {'已设为' if enabled else '已取消'}潮汐重点关注")

    def _on_stock_overlay_removed(self, stock_idx: int):
        if self.frame is None or not (0 <= int(stock_idx) < len(self.frame.get('codes') or ())):
            return
        removed_code = str(self.frame['codes'][int(stock_idx)])
        self._overlay_stock_codes = [code for code in self._overlay_stock_codes if code != removed_code]
        if self._preview_stock_code == removed_code:
            self._preview_stock_code = ''
        self._sync_plot_overlays(self.frame)

    def _stock_context_row(self, index: QModelIndex, view=None):
        model = self.stocks if view is None else view.model()
        if not index.isValid() or model is None:
            return None
        opp_rows = getattr(model, 'opportunity_rows', None)
        md_rows = getattr(model, 'multiday_rows', None)
        rows = opp_rows if opp_rows is not None else md_rows
        if rows is not None:
            row_i = index.row()
            if not (0 <= row_i < len(rows)):
                return None
            rec = rows[row_i] or {}
            code = str(rec.get('code') or '').strip().zfill(6)
            if not code:
                return None
            name = str(rec.get('name') or code)
            stock_idx = -1
            if self.frame is not None:
                codes = self.frame.get('codes') or ()
                if code in codes:
                    stock_idx = codes.index(code)
                    names = self.frame.get('names') or ()
                    if 0 <= stock_idx < len(names) and names[stock_idx]:
                        name = str(names[stock_idx])
            return stock_idx, code, name
        if (self.frame is None or model.data_frame is not self.frame
                or not (0 <= index.row() < len(model.ids))):
            return None
        stock_idx = int(model.ids[index.row()])
        codes = self.frame.get('codes') or ()
        names = self.frame.get('names') or ()
        if not (0 <= stock_idx < len(codes)):
            return None
        code = str(codes[stock_idx])
        name = str(names[stock_idx]) if stock_idx < len(names) else code
        return stock_idx, code, name

    def _locate_sector_and_stock(self, sector_idx: int, code: str):
        if self.frame is not None and 0 <= sector_idx < len(self.frame.get('sectors') or ()):
            combo_idx = self.sector.findData(sector_idx)
            if combo_idx >= 0 and self.sector.currentIndex() != combo_idx:
                self.sector.blockSignals(True)
                self.sector.setCurrentIndex(combo_idx)
                self.sector.blockSignals(False)
        self._located_stock_code = self._selected_stock_code = self._preview_stock_code = code
        self._pending_scroll_to_selected = True
        self._sync_plot_overlays(self.frame)
        self._update_tide_favorite_button()
        # 从右键菜单回调中触发：延后到事件循环空闲再重绘，避免在菜单/选择模型信号栈内 beginResetModel 重入丢焦
        QTimer.singleShot(0, lambda: self._draw(force_tables=True))

    def _show_stock_context_menu(self, pos, view=None):
        view = self.stocks_view if view is None else view
        index = view.indexAt(pos)
        target = self._stock_context_row(index, view)
        if target is None:
            return
        stock_idx, code, name = target
        host = self._host_ref
        sectors_seq = (self.frame.get('sectors') or ()) if self.frame is not None else ()
        sector_value = self.sector.currentData()
        sector_idx = int(sector_value) if sector_value is not None else -1
        sector_name = str(sectors_seq[sector_idx]) if 0 <= sector_idx < len(sectors_seq) else ''
        row_sector_idx = -1
        row_sector_name = ''
        model = view.model() if view is not None else None
        row_list = (
            getattr(model, 'opportunity_rows', None)
            if getattr(model, 'opportunity_rows', None) is not None
            else getattr(model, 'multiday_rows', None)
        )
        if row_list is not None and 0 <= index.row() < len(row_list):
            rec = row_list[index.row()] or {}
            row_sector_name = str(rec.get('sector') or rec.get('current_sector') or '').strip()
            if row_sector_name and row_sector_name in sectors_seq:
                row_sector_idx = sectors_seq.index(row_sector_name)
                if sector_idx < 0:
                    sector_idx = row_sector_idx
                    sector_name = row_sector_name

        menu = QMenu(view)
        menu.setObjectName('marketTideStockMenu')
        menu.setToolTipsVisible(True)
        tide_action = '取消潮汐重点关注' if code in self._tide_favorite_codes else '设为潮汐重点关注'
        menu.addAction(tide_action, lambda _checked=False: self._toggle_tide_favorite(code))
        overlay_action = menu.addAction(('移除' if code in self._overlay_stock_codes else '叠加') + f' {code} 的 3D 走势')
        if self.frame is None or stock_idx < 0:
            overlay_action.setEnabled(False)
        if row_sector_idx >= 0 and row_sector_name:
            menu.addAction(
                f'🎯 潮汐定位【{row_sector_name}】板块',
                lambda _checked=False, sidx=row_sector_idx, c=code: self._locate_sector_and_stock(sidx, c),
            )
        if self._selected_stock_code:
            menu.addAction('🔓 取消右侧选中锁定', lambda _checked=False: self._clear_stock_selection_lock())
        if self._overlay_stock_codes:
            menu.addAction(f'清除全部 3D 个股叠加 ({len(self._overlay_stock_codes)})', self._on_clear_stock_overlay)
        menu.addSeparator()
        menu.addAction(f'📋 复制股票代码 {name} ({code})', lambda _checked=False, c=code: self._copy_stock_code(c))
        menu.addAction('🔍 诊断所选个股', lambda _checked=False, c=code: self._diagnose_watchlist_stock(c))
        menu.addSeparator()
        menu.addAction(f'⚡ 发送到异动联动 {code}', lambda _checked=False, c=code, n=name: self._emit_link_stock(c, n))
        row_rec = dict(row_list[index.row()]) if (row_list is not None and 0 <= index.row() < len(row_list) and isinstance(row_list[index.row()], dict)) else None
        menu.addAction(
            f'📈 打开多周期 VWAP+OBV 视图 (V3信号) {code}',
            lambda _checked=False, c=code, n=name, rr=row_rec: self._open_follow_multiperiod_view(c, n, row_rec=rr),
        )
        menu.addAction(
            f'⚡ 转入跟单策略（0股观察·带预埋位） {code}',
            lambda _checked=False, c=code, n=name, rr=row_rec: self._transfer_stock_to_follow_strategy(c, n, shares=0, row_rec=rr),
        )
        menu.addAction(
            f'⚡ 转入跟单策略（100股试仓·带预埋位） {code}',
            lambda _checked=False, c=code, n=name, rr=row_rec: self._transfer_stock_to_follow_strategy(c, n, shares=100, row_rec=rr),
        )
        open_sbc = getattr(host, 'open_sbc_for_stock', None)
        if callable(open_sbc):
            menu.addAction(f'📈 打开 {name} ({code}) SBC 通道走势图', lambda _checked=False, c=code, n=name, cb=open_sbc: cb(c, n))
        menu.addAction(f'🔍 查看 {name} ({code}) 个股详情', lambda _checked=False, c=code, n=name: self._emit_detail_stock(c, n))
        menu.addAction(f'📈 查看 {name} ({code}) 多日轨迹与盈利曲线', lambda _checked=False, c=code: self._open_catcher_track_detail(c))
        open_dna = getattr(host, '_run_dna_audit_batch', None)
        if callable(open_dna):
            menu.addAction(f'🧬 调出 {name} DNA 特征审计报告', lambda _checked=False, c=code, n=name, cb=open_dna: cb({c: n}))
        menu.addAction(f'🎯 发送到新股次新超短检测工具 ({code})', lambda _checked=False, c=code, n=name: self._send_stock_to_ipo_detector(c, n))
        try:
            from global_favorites import GlobalFavoriteManager
            is_favorite = GlobalFavoriteManager().is_favorite_stock(code)
            favorite_text = '❌ 取消全系统重点关注' if is_favorite else '⭐ 设为全系统重点关注'
        except Exception:
            favorite_text = '⭐ 切换全系统重点关注'
        menu.addAction(f'{favorite_text} {name} ({code})', lambda _checked=False, c=code, n=name: self._toggle_stock_favorite(c, n))
        watchlist = getattr(host, '_tdx_watchlist_dialog', None)
        watchlist_model = getattr(watchlist, '_model', None)
        pinned_codes = getattr(watchlist_model, 'pinned_codes', set())
        pin_text = '⭐ 取消自选监控专属置顶' if code in pinned_codes else '⭐ 设为自选监控专属置顶'
        menu.addAction(f'{pin_text} {code}', lambda _checked=False, c=code: self._toggle_watchlist_pin(c))
        if self.frame is not None and 0 <= sector_idx < len(sectors_seq) and sector_name and callable(getattr(host, 'on_sector_clicked', None)):
            member_codes = [str(self.frame['codes'][i]) for i in self.frame['groups'][sector_idx]]
            menu.addSeparator()
            menu.addAction(f'📊 查看【{sector_name}】板块成分股明细',
                           lambda _checked=False, s=sector_name, members=member_codes, cb=host.on_sector_clicked: cb(s, member_codes=members))
        for label, method in (
            ('🔥 打开每日涨停天梯看板', 'open_daily_limit_up_analyzer'),
            ('📊 打开板块雷达', 'open_hot_sector_leaderboard'),
            ('🔄 打开主线回踩深挖', 'open_sector_rotation_miner'),
        ):
            callback = getattr(host, method, None)
            if callable(callback):
                menu.addAction(label, callback)
        try:
            chosen = menu.exec(view.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()
        if chosen == overlay_action:
            if code in self._overlay_stock_codes:
                self._overlay_stock_codes = [value for value in self._overlay_stock_codes if value != code]
            else:
                self._overlay_stock_codes.append(code)
            self._sync_plot_overlays(self.frame)

    def _transfer_stock_to_follow_strategy(
        self,
        code: str,
        name: str = '',
        *,
        shares: int = 0,
        row_rec: Optional[dict] = None,
    ):
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            from ats.ui.market_tide_stock_catch import transfer_stock_to_follow_manager
            v3_info = CatcherAlignmentEngine.get_instance().get_stock_v3_info(code)
            pos = transfer_stock_to_follow_manager(
                code, name,
                shares=shares,
                row_rec=row_rec,
                v3_info=v3_info,
                host=self._host_ref,
            )
            mode_txt = '0股观察' if int(shares) <= 0 else f'{int(shares)}股试仓(T+1锁定)'
            msg = f"⚡ 已转入跟单策略: {getattr(pos, 'code', code)} {getattr(pos, 'name', name)} · {mode_txt}"
            self.status.setText(msg)
            win = getattr(self, '_stock_catch_window', None)
            if win is not None and hasattr(win, 'status'):
                win.status.setText(msg)
        except Exception as exc:
            self.status.setText(f'转入跟单策略失败: {exc}')

    def _jump_to_v3_replay(self, day: str, slot: int, code: str = ''):
        try:
            if day:
                idx = self.day.findData(day)
                if idx >= 0 and self.day.currentIndex() != idx:
                    self.day.setCurrentIndex(idx)
            if slot >= 0:
                self.slider.setValue(max(0, min(int(slot), self.slider.maximum())))
            if code and self.frame is not None:
                c6 = str(code).strip().zfill(6)
                codes_f = self.frame.get('codes') or ()
                hit = next((i for i, c in enumerate(codes_f) if str(c).strip().zfill(6) == c6), -1)
                if hit >= 0:
                    self._selected_stock_code = c6
                    self.plot.selected_stocks = {hit}
            self._draw(force_tables=True)
        except Exception:
            log.debug('跳转 V3 回放槽位异常', exc_info=True)

    def _open_catcher_track_detail(self, code: str):
        from ats.ui.catcher_stock_detail_dialog import open_catcher_track_detail
        win = self._stock_catch_window
        open_catcher_track_detail(
            code,
            parent=self,
            on_link_stock=self._emit_link_stock,
            on_favorite_changed=(lambda _c, _f: win._refresh_global_favorites()) if win is not None else None,
        )

    def _copy_stock_code(self, code: str):
        QApplication.clipboard().setText(str(code))
        self.status.setText(f'已复制代码 {code}')

    def _diagnose_watchlist_stock(self, code: str):
        try:
            host = self._host_ref
            open_watchlist = getattr(host, 'open_tdx_watchlist_monitor', None)
            dialog = open_watchlist() if callable(open_watchlist) else getattr(host, '_tdx_watchlist_dialog', None)
            diagnose = getattr(dialog, '_diagnose_stock', None)
            if callable(diagnose):
                diagnose(str(code))
            else:
                self.status.setText('自选监控诊断暂不可用')
        except Exception as exc:
            log.debug('从潮汐窗口调用自选监控诊断失败: %s', exc)
            self.status.setText(f'自选监控诊断失败 · {code}')

    def _toggle_watchlist_pin(self, code: str):
        try:
            host = self._host_ref
            open_watchlist = getattr(host, 'open_tdx_watchlist_monitor', None)
            dialog = open_watchlist() if callable(open_watchlist) else getattr(host, '_tdx_watchlist_dialog', None)
            toggle = getattr(dialog, '_toggle_pin', None)
            if callable(toggle):
                toggle(str(code))
            else:
                self.status.setText('ATS 自选监控暂不可用')
        except Exception as exc:
            log.debug('切换自选监控置顶失败 %s: %s', code, exc)
            self.status.setText(f'ATS 自选监控置顶切换失败 · {code}')

    def _send_stock_to_ipo_detector(self, code: str, name: str):
        try:
            from ats.ui.ipo_detector_ipc import send_stock_to_ipo_detector
            accepted = send_stock_to_ipo_detector(str(code), str(name))
        except Exception as exc:
            log.debug('发送 %s 到次新超短检测工具失败: %s', code, exc)
            accepted = False
        self.status.setText(f'已发送 {code} 到次新超短检测工具' if accepted else f'次新超短检测工具发送失败 · {code}')

    def _toggle_stock_favorite(self, code: str, name: str):
        try:
            from ats.ui.favorite_actions import submit_favorite_action

            def completed(_owner, _result, error):
                self.status.setText(
                    f'全系统重点关注切换失败 · {code}' if error is not None
                    else f'【{name or code}】关注状态已保存'
                )

            submit_favorite_action(
                self,
                'toggle_favorite_stock_result',
                str(code),
                success_message=f'【{name or code}】关注状态已保存',
                on_complete=completed,
            )
        except Exception as exc:
            log.debug('切换 %s 全系统重点关注失败: %s', code, exc)
            self.status.setText(f'全系统重点关注切换失败 · {code}')

    def _on_detail_button_clicked(self):
        if self.frame is None or self.stocks.data_frame is not self.frame or not len(self.stocks.ids):
            return
        idx = self.stocks_view.currentIndex()
        row = idx.row() if idx.isValid() and 0 <= idx.row() < len(self.stocks.ids) else 0
        k = int(self.stocks.ids[row])
        self._emit_detail_stock(str(self.frame['codes'][k]), str(self.frame['names'][k]))

    def _toggle_pin_from_item(self, item: dict):
        sid = int(item.get('sid', -1))
        if sid < 0:
            return
        if sid in self.pinned_tracks:
            self.pinned_tracks.pop(sid, None)
        else:
            slot = int(self.slider.value())
            self.pinned_tracks[sid] = dict(
                sid=sid,
                pin_slot=slot,
                pin_time_str=minute_label(slot),
                pin_sec_pct=float(item.get('day_pct', 0.0)),
                lead_code=str(item.get('lead_code') or ''),
                lead_name=str(item.get('lead_name') or ''),
                pin_lead_px=float(item.get('lead_px', float('nan'))),
                op_state=str(item.get('op_state') or '—'),
            )
        self.plot.set_pinned_tracks(self.pinned_tracks)
        self._refresh_pin_views()

    def _toggle_pin_current(self):
        if self.frame is None:
            return
        k_val = self.sector.currentData()
        sid = int(k_val) if k_val is not None else -1
        if not (0 <= sid < len(self.frame['sectors'])):
            return
        if sid in self.pinned_tracks:
            self.pinned_tracks.pop(sid, None)
        else:
            t = int(self.slider.value())
            dp_m = self.frame.get('day_pct')
            sec_pct = float(dp_m[t, sid]) if dp_m is not None and np.isfinite(dp_m[t, sid]) else 0.0
            # 标记优先沿用用户选中的成分股。
            idx = self.stocks_view.currentIndex()
            l_code = l_name = ''
            l_px = float('nan')
            op_state = '—'
            if idx.isValid() and 0 <= idx.row() < len(self.stocks.ids):
                sk = int(self.stocks.ids[idx.row()])
                l_code = str(self.frame['codes'][sk])
                l_name = str(self.frame['names'][sk])
                px_m = self.frame.get('prices')
                l_px = float(px_m[t, sk]) if px_m is not None and np.isfinite(px_m[t, sk]) else float('nan')
                op_state = _stock_state(self.frame, t, sk)
            else:
                l_code, l_name, _lpct, l_px, op_state = _pick_actionable_lead(self.frame, sid, t)
            self.pinned_tracks[sid] = dict(
                sid=sid,
                pin_slot=t,
                pin_time_str=minute_label(t),
                pin_sec_pct=sec_pct,
                lead_code=l_code,
                lead_name=l_name,
                pin_lead_px=l_px,
                op_state=op_state,
            )
        self.plot.set_pinned_tracks(self.pinned_tracks)
        self._refresh_pin_views()

    def _on_filter_pinned_toggled(self, _only: bool):
        self._refresh_pin_views()

    def _on_clear_pins(self):
        self.pinned_tracks.clear()
        self.plot.set_pinned_tracks(self.pinned_tracks)
        self._refresh_pin_views()

    def _refresh_pin_views(self):
        if self.frame is None:
            return
        t = int(self.slider.value())
        k_val = self.sector.currentData()
        k = int(k_val) if k_val is not None else -1
        mode = self.kind_filter.currentData() or 'all'
        self.catch_strip.set_frame(self.frame, t, k, _kind_mask(self.frame, mode), pinned_tracks=self.pinned_tracks,
                                   reference_day=_replay_previous_day(self.plot.replay, t) if self._multiday_linked else None)

    def _on_live_water_toggled(self, checked):
        if checked:
            metric = self.metric_box.currentData() or 'vwap_bias'
            if metric not in LIVE_WATER_METRICS:
                idx = self.metric_box.findData('vwap_bias')
                if idx >= 0:
                    prev = self.metric_box.blockSignals(True)
                    try:
                        self.metric_box.setCurrentIndex(idx)
                    finally:
                        self.metric_box.blockSignals(prev)
        else:
            self._live_water_history.clear()
        self._refresh_live_water()

    def _on_live_water_days_changed(self):
        self._schedule_save_layout()
        if self.live_water_btn.isChecked():
            self._refresh_live_water()

    def _open_stock_catch(self, *, activate=True):
        window = self._stock_catch_window
        if window is None:
            window = StockCatchDialog(_stock_catch_state, self._config_storage_path, self)
            self._stock_catch_window = window
            view = window.view
            view.installEventFilter(self)
            view.viewport().installEventFilter(self)
            view.clicked.connect(lambda index: self._on_stock_clicked(index, view))
            view.doubleClicked.connect(lambda index: self._on_stock_double_clicked(index, view))
            view.customContextMenuRequested.connect(lambda pos: self._show_stock_context_menu(pos, view))
            window.favorite_toggled.connect(self._toggle_tide_favorite)
            window.current_row_changed.connect(lambda index: self._on_stock_current_changed(index, None, view))
        dock = getattr(window, '_magnetic_dock', None)
        window._closing_with_ats = False
        if getattr(window, '_closing', False) or getattr(dock, '_closed', False):
            window._closing = False
            if dock is not None:
                dock.on_window_reopened()
        if getattr(window, 'is_hidden_state', False):
            if activate:
                window.show_normal_position()
            else:
                if dock is not None and not dock.ensure_handle_visible():
                    window.hide_to_edge()
                window.model.set_favorites(self._tide_favorite_codes)
                if hasattr(window, '_refresh_global_favorites'):
                    window._refresh_global_favorites()
                self._update_stock_catch()
                window.save(visible=True)
                return
        else:
            window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
            window.show()
            if activate:
                window.raise_()
                window.activateWindow()
        window.model.set_favorites(self._tide_favorite_codes)
        if hasattr(window, '_refresh_global_favorites'):
            window._refresh_global_favorites()
        self._update_stock_catch()
        window.save()

    def _restore_stock_catch(self, *, reopening=False):
        if (reopening or self._stock_catch_window is None) and StockCatchDialog.restore_visible(self._config_storage_path):
            self._open_stock_catch(activate=False)

    def _stock_catch_visible(self):
        return self._stock_catch_window is not None and self._stock_catch_window.isVisible()

    def _stock_catch_active_or_docked(self):
        w = self._stock_catch_window
        return w is not None and not getattr(w, '_closing', False) and (
            w.isVisible() or bool(getattr(w, 'is_hidden_state', False))
        )

    def _update_stock_catch(self):
        if not self._stock_catch_active_or_docked():
            return
        frame = self.frame
        if frame is None:
            mode = ''
        elif self._multiday_linked:
            mode = '多日回放'
        elif self.follow.isChecked() and not self.day.currentData():
            mode = '跟随最新'
            freshness = self._quote_mode(frame, self.slider.value())
            if freshness != '盘中行情':
                mode += ' · ' + freshness
        else:
            mode = '单日回放'
        problem = '行情读取失败' if self._read_error else (frame or {}).get('cache_error', '')
        if problem:
            mode = f'{mode} · {problem}' if mode else problem
        self._stock_catch_window.update_frame(frame, self.slider.value(), mode)

    def _refresh_live_water(self):
        if self._closing:
            return
        if self.frame is not None:
            self._draw(force_tables=True)
        else:
            self._show_live_water_status(self.live_water_btn.isChecked(), '历史水位 · 等待当前交易日')

    def _show_live_water_status(self, show, message=''):
        if show and self._live_water_status.text() != message:
            self._live_water_status.setText(message)
        if self._live_water_status.isHidden() == show:
            self._live_water_status.setVisible(show)
        if self.top_view.isColumnHidden(self.top.WATER_COLUMN) == show:
            self.top_view.setColumnHidden(self.top.WATER_COLUMN, not show)

    def _auto_fit_tables(self, save: bool = True):
        """按当前面板视口宽度自动均分各列权重，消除截断与横向滚动条并持久化。"""
        vw_top = max(1, self.top_view.viewport().width() - 4)
        top_weights = (0.055, 0.18, 0.08, 0.08, 0.08, 0.07, 0.075, 0.075, 0.165, 0.14, 0.11, 0.11)
        top_mins = (28, 70, 42, 44, 44, 38, 41, 40, 74, 60, 60, 60)
        self._fit_visible_columns(self.top_view, vw_top, (*top_weights, 0.12), (*top_mins, 80))

        vw_stk = max(1, self.stocks_view.viewport().width() - 4)
        stk_weights = (0.11, 0.145, 0.10, 0.11, 0.10, 0.10, 0.175, 0.16)
        stk_mins = (49, 61, 44, 46, 44, 49, 74, 66)
        self._fit_visible_columns(self.stocks_view, vw_stk, stk_weights, stk_mins)

        if save:
            for tbl in (self.top_view, self.stocks_view):
                fn = getattr(tbl, 'save_header_state', None)
                if callable(fn):
                    fn(sync=True)

    @staticmethod
    def _fit_visible_columns(table, viewport, weights, minimums):
        columns = [col for col in range(len(weights)) if not table.isColumnHidden(col)]
        total = sum(weights[col] for col in columns)
        remaining = max(0, viewport - sum(minimums[col] for col in columns))
        for col in columns:
            table.setColumnWidth(col, minimums[col] + int(remaining * weights[col] / total))

    def _apply_column_policy(self):
        for col in (4, 5, 6, 7):
            self.top_view.setColumnHidden(col, not self._show_auxiliary_columns and col != self._sector_sort_col)
        self.stocks_view.setColumnHidden(5, not self._show_auxiliary_columns and self._stock_sort_col != 5)

    def _reset_default_widths(self):
        for col, w_px in enumerate(self._sector_default_widths):
            self.top_view.setColumnWidth(col, w_px)
        for col, w_px in enumerate(self._stock_default_widths):
            self.stocks_view.setColumnWidth(col, w_px)
        for tbl in (self.top_view, self.stocks_view):
            fn = getattr(tbl, 'save_header_state', None)
            if callable(fn):
                fn(sync=True)

    def _show_header_menu(self, table_view: QTableView, pos):
        menu = QMenu(table_view)
        act_auto = menu.addAction('自动适配列宽')
        act_reset = menu.addAction('恢复默认列宽')
        act_auxiliary = menu.addAction('显示辅助列')
        act_auxiliary.setCheckable(True)
        act_auxiliary.setChecked(self._show_auxiliary_columns)
        chosen = menu.exec(table_view.horizontalHeader().mapToGlobal(pos))
        if chosen == act_auto:
            self._auto_fit_tables(save=True)
        elif chosen == act_reset:
            self._reset_default_widths()
        elif chosen == act_auxiliary:
            self._show_auxiliary_columns = act_auxiliary.isChecked()
            self._apply_column_policy()

    def _schedule_save_layout(self):
        if not hasattr(self, '_layout_save_timer'):
            self._layout_save_timer = QTimer(self)
            self._layout_save_timer.setSingleShot(True)
            self._layout_save_timer.setInterval(300)
            self._layout_save_timer.timeout.connect(self._save_ui_layout)
        self._layout_save_timer.start()

    def _save_ui_layout(self):
        if _save_cfg_nodes is None:
            return
        try:
            double_active = bool(getattr(self, '_double_size_active', False))
            orig_rect = getattr(self, '_double_size_orig_rect', None)
            if double_active and orig_rect is not None and orig_rect.isValid():
                rect = QRect(orig_rect)
                is_max = False
            else:
                rect = self.normal_geometry if self.normal_geometry is not None else (
                    self.normalGeometry() if self.isMaximized() or self.isMinimized() else self.geometry()
                )
                is_max = bool(self.isMaximized())
            fs_x, fs_y, fs_w, fs_h, fs_col = self.plot.flat_stock_overlay.export_layout()
            payload = {
                'splitter_hex': self.split.saveState().toHex().data().decode('utf-8'),
                'catch_pos': [int(self.catch_strip.x()), int(self.catch_strip.y())],
                'catch_collapsed': bool(self.catch_strip._collapsed),
                'flat_stock_pos': [int(fs_x), int(fs_y)],
                'flat_stock_size': [int(fs_w), int(fs_h)],
                'flat_stock_collapsed': bool(fs_col),
                'plot_angle': round(float(self.plot.angle), 4),
                'plot_tilt': round(float(self.plot.tilt), 4),
                'plot_zoom': round(float(self.plot.zoom), 4),
                'plot_vertical_pan': round(float(self.plot.vertical_pan), 4),
                'callout_x': round(float(self.plot.callout_offset_x), 4),
                'callout_y': round(float(self.plot.callout_offset_y), 4),
                'callout_scale': round(float(self.plot.callout_scale), 4),
                'metric_mode': str(self.metric_box.currentData() or 'vwap_bias'),
                'render_style': str(self.style_box.currentData() or 'surface'),
                'kind_filter': str(self.kind_filter.currentData() or 'all'),
                'live_water_days': self.live_water_days_box.currentData(),
                'voice_alert_enabled': bool(self.voice_alert_btn.isChecked()),
                'win_size': [int(rect.width()), int(rect.height())],
                'window_rect': [int(rect.x()), int(rect.y()), int(rect.width()), int(rect.height())],
                'anchor_edge': self._magnetic_dock.get_anchor_edge(),
                'is_hidden_state': bool(self.is_hidden_state),
                'is_maximized': is_max,
            }
            _save_cfg_nodes(
                {
                    'market_tide_ui_layout_v1': payload,
                    'market_tide_view_presets_v1': dict(self.plot.view_presets),
                },
                config_path=self._config_storage_path,
            )
        except Exception as exc:
            log.debug('保存潮汐UI布局失败: %s', exc)

    def _restore_ui_layout(self):
        if self._layout_restored:
            return
        self._layout_restored = True
        if _load_cfg_node is None:
            return
        try:
            self._load_tide_favorites()
            self._sync_plot_overlays()
            self._update_tide_favorite_button()
            cfg = _load_cfg_node('market_tide_ui_layout_v1', {}, config_path=self._config_storage_path)
            if isinstance(cfg, dict):
                w_sz = cfg.get('win_size')
                if isinstance(w_sz, (list, tuple)) and len(w_sz) == 2:
                    rw = max(960, min(2400, int(w_sz[0])))
                    rh = max(640, min(1500, int(w_sz[1])))
                    self.resize(rw, rh)
                rect_data = cfg.get('window_rect')
                if isinstance(rect_data, (list, tuple)) and len(rect_data) == 4:
                    rect = tuple(int(v) for v in rect_data)
                    self._magnetic_dock.restore_snapshot_geometry(
                        rect,
                        edge=cfg.get('anchor_edge'),
                        hidden=bool(cfg.get('is_hidden_state', False)),
                        maximized=bool(cfg.get('is_maximized', False)),
                        infer_edge='anchor_edge' not in cfg,
                    )
                s_hex = cfg.get('splitter_hex')
                if isinstance(s_hex, str) and s_hex:
                    self.split.restoreState(QByteArray.fromHex(s_hex.encode('utf-8')))
                if 'plot_angle' in cfg or 'plot_tilt' in cfg or 'plot_zoom' in cfg or 'plot_vertical_pan' in cfg:
                    pa = float(cfg.get('plot_angle', self.plot.angle))
                    pt = max(-0.95, min(0.95, float(cfg.get('plot_tilt', self.plot.tilt))))
                    pz = max(0.65, min(1.85, float(cfg.get('plot_zoom', self.plot.zoom))))
                    pvp = max(-0.32, min(0.32, float(cfg.get('plot_vertical_pan', self.plot.vertical_pan))))
                    self.plot.set_camera(pa, pt, pz, pvp)
                self.plot.callout_offset_x = max(-1.0, min(1.0, float(cfg.get('callout_x', 0.0))))
                self.plot.callout_offset_y = max(-1.0, min(1.0, float(cfg.get('callout_y', 0.0))))
                self.plot.callout_scale = max(0.7, min(1.6, float(cfg.get('callout_scale', 1.0))))
                for box, key in ((self.metric_box, 'metric_mode'), (self.style_box, 'render_style'),
                                 (self.kind_filter, 'kind_filter'), (self.live_water_days_box, 'live_water_days')):
                    val = cfg.get(key)
                    if val is not None:
                        b_idx = box.findData(val)
                        if b_idx >= 0:
                            box.blockSignals(True)
                            box.setCurrentIndex(b_idx)
                            box.blockSignals(False)
                voice_enabled = bool(cfg.get('voice_alert_enabled', True))
                prev_voice_blk = self.voice_alert_btn.blockSignals(True)
                try:
                    self.voice_alert_btn.setChecked(voice_enabled)
                finally:
                    self.voice_alert_btn.blockSignals(prev_voice_blk)
                global _TIDE_VOICE_ALERT_ENABLED
                _TIDE_VOICE_ALERT_ENABLED = voice_enabled
                c_col = bool(cfg.get('catch_collapsed', False))
                self.catch_strip.set_collapsed(c_col, emit_sig=False)
                c_pos = cfg.get('catch_pos')
                if isinstance(c_pos, (list, tuple)) and len(c_pos) == 2:
                    self.catch_strip.move(int(c_pos[0]), int(c_pos[1]))
                self.catch_strip.clamp_to_parent()
                if any(k in cfg for k in ('flat_stock_pos', 'flat_stock_size', 'flat_stock_collapsed')):
                    self.plot.flat_stock_overlay.restore_layout(
                        pos=cfg.get('flat_stock_pos'),
                        size=cfg.get('flat_stock_size'),
                        collapsed=bool(cfg.get('flat_stock_collapsed', False)),
                    )
            saved_presets = _load_cfg_node('market_tide_view_presets_v1', {}, config_path=self._config_storage_path)
            if isinstance(saved_presets, dict):
                self.plot.set_view_presets(saved_presets)
            # 若首次运行尚无历史列宽记录，自动贴合当前视口一次
            saved_hdr = _load_cfg_node('market_tide_sector_header_v1', None, config_path=self._config_storage_path)
            if not saved_hdr:
                if not hasattr(self, '_auto_fit_timer'):
                    self._auto_fit_timer = QTimer(self)
                    self._auto_fit_timer.setSingleShot(True)
                    self._auto_fit_timer.timeout.connect(lambda: self._auto_fit_tables(save=False))
                self._auto_fit_timer.start(40)
        except Exception as exc:
            log.debug('恢复潮汐UI布局失败: %s', exc)

    def _is_dock_suppressed(self) -> bool:
        if (
            self.play.isChecked()
            or self.animation.isActive()
            or self._multiday_linked
            or getattr(self, '_double_size_active', False)
        ):
            return True
        replay = getattr(self, '_multiday_dialog', None)
        if replay is not None:
            try:
                from PyQt6.sip import isdeleted
                if not isdeleted(replay) and replay.isVisible():
                    return True
            except Exception:
                pass
        return False

    def _sync_dock_suppression(self):
        suppressed = self._is_dock_suppressed()
        self._dock_suppressed = suppressed
        if suppressed:
            if hasattr(self, 'snap_timer'):
                self.snap_timer.stop()
            if hasattr(self, 'hover_timer'):
                self.hover_timer.stop()
        elif (
            self.isVisible()
            and self.anchor_edge
            and not self.is_hidden_state
            and not self.isMaximized()
            and not self.isFullScreen()
            and not self.stays_on_top
            and not getattr(self, '_closing', False)
            and hasattr(self, 'hover_timer')
        ):
            self.leave_ticks = 0
            if not self.hover_timer.isActive():
                self.hover_timer.start()

    def _on_snap_timer_timeout(self):
        if self._is_dock_suppressed():
            self.snap_timer.stop()
            return
        self._magnetic_dock.detect_and_snap()

    def _on_hover_timer_timeout(self):
        if self._is_dock_suppressed():
            self.hover_timer.stop()
            return
        self._magnetic_dock.check_hover()

    def _toggle_double_size(self, checked: bool):
        checked = bool(checked)
        if checked:
            if self._double_size_active and self._double_size_orig_rect is not None:
                return
            if self.is_hidden_state:
                self.show_normal_position()
            if self.isMaximized() or self.isFullScreen():
                orig = QRect(self.normal_geometry if self.normal_geometry is not None else self.normalGeometry())
                self.showNormal()
            else:
                orig = QRect(self.geometry())
                if (not orig.isValid() or orig.width() <= 0 or orig.height() <= 0) and self.normal_geometry is not None:
                    orig = QRect(self.normal_geometry)
            if not orig.isValid() or orig.width() <= 0 or orig.height() <= 0:
                orig = QRect(self.geometry())
            self._double_size_orig_rect = QRect(orig)
            self._double_size_active = True
            screen = self.screen() or QApplication.primaryScreen()
            avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
            cg = self.geometry()
            fg = self.frameGeometry()
            left_pad = max(0, cg.left() - fg.left()) if fg.isValid() and cg.isValid() else 0
            top_pad = max(0, cg.top() - fg.top()) if fg.isValid() and cg.isValid() else 0
            frame_dx = max(0, fg.width() - cg.width()) if fg.isValid() and cg.isValid() else 0
            frame_dy = max(0, fg.height() - cg.height()) if fg.isValid() and cg.isValid() else 0
            max_w = max(960, avail.width() - frame_dx)
            max_h = max(640, avail.height() - frame_dy)
            target_w = min(max_w, max(960, orig.width() * 2))
            target_h = min(max_h, max(640, orig.height() * 2))
            min_x = avail.left() + left_pad
            max_x = avail.left() + left_pad + max(0, max_w - target_w)
            min_y = avail.top() + top_pad
            max_y = avail.top() + top_pad + max(0, max_h - target_h)
            nx = max(min_x, min(orig.x(), max_x))
            ny = max(min_y, min(orig.y(), max_y))
            self._is_programmatic_move = True
            try:
                self.setGeometry(nx, ny, target_w, target_h)
            finally:
                self._is_programmatic_move = False
            self._sync_dock_suppression()
        else:
            orig = self._double_size_orig_rect
            self._double_size_active = False
            self._double_size_orig_rect = None
            if orig is not None and orig.isValid():
                self._is_programmatic_move = True
                try:
                    self.setGeometry(orig)
                finally:
                    self._is_programmatic_move = False
                if self.anchor_edge and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen()):
                    self.normal_geometry = QRect(orig)
            self._sync_dock_suppression()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.catch_strip.clamp_to_parent()
        if not getattr(self, '_double_size_active', False):
            if self.anchor_edge and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen()
                                         or self._in_snap_action):
                self.normal_geometry = self.geometry()
            if self._layout_restored:
                self._schedule_save_layout()

    def moveEvent(self, event):
        super().moveEvent(event)
        if not hasattr(self, 'snap_timer'):
            return
        if (
            self.is_hidden_state
            or self.isMaximized()
            or self.isFullScreen()
            or self._in_snap_action
            or self._is_dock_suppressed()
        ):
            self.snap_timer.stop()
        elif self.isVisible():
            self.snap_timer.start(300)

    def show_normal_position(self):
        self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def nativeEvent(self, event_type, message):
        if os.name == 'nt' and event_type == b'windows_generic_MSG':
            try:
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if (
                    self._activate_message
                    and msg.message == self._activate_message
                    and not getattr(self, '_closing', False)
                ):
                    QTimer.singleShot(0, self.show_normal_position)
                    return True, 0
            except (AttributeError, TypeError, ValueError, OSError):
                log.debug('处理潮汐3D激活消息失败', exc_info=True)
        return False, 0

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_R and event.modifiers() & Qt.KeyboardModifier.AltModifier:
            event.ignore()
            return
        if event.key() == Qt.Key.Key_Escape:
            # 取消 QDialog 默认 ESC 关闭窗口，避免操盘时误触关闭；若右侧有锁定则顺便解除
            if getattr(self, '_selected_stock_code', ''):
                self._clear_stock_selection_lock()
            event.accept()
            return
        if self._magnetic_dock.handle_key_press(event):
            return
        super().keyPressEvent(event)

    def _on_magnetic_status(self, message: str):
        if hasattr(self, 'status'):
            self.status.setText(str(message))

    def _toggle_stay_on_top(self):
        from ats.ui.styles import set_seamless_stay_on_top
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
        self._schedule_save_layout()

    @staticmethod
    def _docked_refresh_interval_ms() -> int:
        try:
            from JohnsonUtil import commonTips as cct
            sec = float(getattr(cct, 'duration_sleep_time', getattr(getattr(cct, 'CFG', None), 'duration_sleep_time', 45)))
        except Exception:
            sec = 45.0
        return max(10000, int(round(max(10.0, sec) * 1000.0)))

    def _is_market_active(self) -> bool:
        try:
            from ats.tdx_realtime_fetcher import is_trading_time
            return bool(is_trading_time()[0])
        except Exception:
            return False

    def _refresh_interval_ms(self):
        if (
            self.frame is not None
            and not self._is_market_active()
            and not (hasattr(self, 'play') and self.play.isChecked())
        ):
            try:
                from power_mode_bridge import is_deep_low_power as _pmb_is_low
                if _pmb_is_low():
                    return 180000
            except Exception:
                pass
            return 60000
        if self.is_hidden_state and not self._stock_catch_visible():
            return self._docked_refresh_interval_ms()
        return 3000

    def showEvent(self, event):
        was_closed = self._closing
        self._closing = False
        self._closing_with_ats = False
        if was_closed:
            self._magnetic_dock.on_window_reopened()
        super().showEvent(event)
        self._restore_ui_layout()
        self._apply_column_policy()
        if self.frame is None and not self.status.text():
            self.status.setText('正在读取全局潮汐行情…')
        docked = bool(getattr(self, 'is_hidden_state', False))
        if self.isVisible() and not docked:
            self._restore_stock_catch(reopening=was_closed)
            self.timer.setInterval(self._refresh_interval_ms())
            self.timer.start()
            if self.anchor_edge and not self._is_dock_suppressed() and not self.hover_timer.isActive():
                self.hover_timer.start()
            if self.frame is not None:
                self._draw(force_tables=False)
                self._status()
                req_day = self.day.currentData() or ''
                day_stale = self._is_live_day_stale(req_day)
                stale_age = (time.monotonic() - self._last_heartbeat_ts) >= 3.0
                if day_stale or stale_age:
                    QTimer.singleShot(50, lambda: self.refresh(force=True))
                else:
                    QTimer.singleShot(50, self.refresh)
            else:
                self.refresh()
        elif docked:
            # 启动即磁吸停靠时也在后台跟随系统 cct.duration_sleep_time 低频加载/保鲜，更新磁吸把手
            self._restore_stock_catch(reopening=was_closed)
            self.timer.setInterval(self._refresh_interval_ms())
            self.timer.start()
            if self.frame is None:
                self.refresh()

    def hideEvent(self, event):
        docked = bool(getattr(self, 'is_hidden_state', False)) and not self._closing
        if docked or (not self._closing and self._stock_catch_active_or_docked()):
            self.timer.setInterval(self._refresh_interval_ms())
            if not self.timer.isActive():
                self.timer.start()
        else:
            self.timer.stop()
        self.snap_timer.stop()
        self.hover_timer.stop()
        self.play.setChecked(False)
        super().hideEvent(event)

    def closeEvent(self, event):
        self._closing = True
        self._multiday_alert_seen.clear()
        global _MARKET_TIDE_INSTANCE
        if _MARKET_TIDE_INSTANCE is self:
            _MARKET_TIDE_INSTANCE = None
        self._ipc_refresh_pending = False
        self._read_error = ''
        if self._stock_catch_window is not None:
            if not getattr(self._stock_catch_window, '_closing', False):
                if getattr(self, '_closing_with_ats', False):
                    self._stock_catch_window._closing_with_ats = True
                self._stock_catch_window.save()
                self._stock_catch_window._closing = True
            if hasattr(self._stock_catch_window, '_magnetic_dock'):
                self._stock_catch_window._magnetic_dock.on_window_closed()
            self._stock_catch_window.hide()
            self._stock_catch_window.update_frame(None, 0, '')
        self.live_water_btn.setChecked(False)
        if self._multiday_dialog is not None:
            self._multiday_dialog.close()
        if getattr(self, '_follow_preview_dialog', None) is not None:
            self._follow_preview_dialog.close()
        self.timer.stop()
        if hasattr(self, '_auto_fit_timer'):
            self._auto_fit_timer.stop()
        if hasattr(self, '_ipc_debounce_timer'):
            self._ipc_debounce_timer.stop()
        self.animation.stop()
        self.plot._lod_timer.stop()
        self.snap_timer.stop()
        self.hover_timer.stop()
        self.play.setChecked(False)
        self._save_ui_layout()
        if getattr(self, '_double_size_active', False):
            self._double_size_active = False
            self._double_size_orig_rect = None
            prev_blk = self.double_size_btn.blockSignals(True)
            try:
                self.double_size_btn.setChecked(False)
            finally:
                self.double_size_btn.blockSignals(prev_blk)
            self._sync_dock_suppression()
        for tbl in (self.top_view, self.stocks_view):
            fn = getattr(tbl, 'save_header_state', None)
            if callable(fn):
                try:
                    fn(sync=True)
                except Exception:
                    pass
        self.epoch += 1
        self.frame = None
        self._last_stock_sig = self._last_sector_sig = None
        self.catch_strip.set_replay(None)
        self.catch_strip.set_frame(None, 0, -1)
        self.plot.show_frame(None, 0, -1)
        self.top.set_frame(None, 0, [])
        self.stocks.set_frame(None, 0, np.array([], dtype=int))
        if self.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose) and not self.busy:
            self.source.release_memory()
        self._magnetic_dock.on_window_closed()
        super().closeEvent(event)
        if event.isAccepted():
            self.closed.emit()

    def _day_changed(self):
        self._multiday_pending = None
        self._multiday_linked = False
        self._multiday_prefetched = None
        self.epoch += 1
        self.frame = None
        self._read_error = ''
        self._update_stock_catch()
        self._last_sector_sig = None
        self._last_stock_sig = None
        self._selected_stock_code = ''
        self._located_stock_code = ''
        self._preview_stock_code = ''
        self._stock_press_preview = None
        self._stock_double_click_code = ''
        self._overlay_stock_codes.clear()
        self.pinned_tracks.clear()
        self.plot.set_pinned_tracks(self.pinned_tracks)
        self.plot.set_selected_stocks((), pinned_codes=())
        self.plot.set_highlighted_sectors(())
        self.catch_strip.set_replay(None)
        self.catch_strip.set_frame(None, 0, -1, pinned_tracks=self.pinned_tracks)
        self.plot.show_frame(None, 0, -1)
        self.top.set_frame(None, 0, [])
        self.stocks.set_frame(None, 0, np.array([], dtype=int))
        self._sector_replay_status.hide()
        self.sector_summary.setText('读取所选交易日…')
        self.clock.setText('—')
        self.status.setText('读取所选交易日…')
        self.play.setChecked(False)
        self.follow.setChecked(not self.day.currentData())
        self._sync_dock_suppression()
        self.refresh()

    def _open_multiday(self):
        from ats.ui.market_tide_multiday import MultiDayDialog
        existing = getattr(self, '_multiday_dialog', None)
        if existing is not None:
            from PyQt6.sip import isdeleted
            if not isdeleted(existing) and existing.isVisible():
                existing.raise_()
                existing.activateWindow()
                return
        days = [self.day.itemData(i) for i in range(1, self.day.count())]
        if not days:
            self.status.setText('尚无可回放交易日')
            return
        idx = self.sector.currentData()
        selected = self.frame['sectors'][int(idx)] if self.frame is not None and idx is not None and 0 <= int(idx) < len(self.frame['sectors']) else ''
        dialog = MultiDayDialog(days, self.source, selected, self.metric_box.currentData() or 'vwap_bias', self,
                                config_storage_path=self._config_storage_path)
        dialog.position_selected.connect(self._multiday_position)
        dialog.metric_changed.connect(self._on_multiday_metric_changed)
        dialog.play_toggled.connect(self._on_multiday_play_toggled)
        dialog.test_alert_toggled.connect(self._on_multiday_test_alert_toggled)
        dialog.continuous_btn.toggled.connect(self._draw)
        dialog.finished.connect(lambda _result: self._multiday_closed(dialog))
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._multiday_dialog = dialog
        self._multiday_alert_seen.clear()
        self._pending_prune_day_models = False
        dialog.show()
        self._sync_dock_suppression()

    def _on_multiday_test_alert_toggled(self, checked: bool):
        self._multiday_alert_seen.clear()
        if checked:
            self.status.setText('已开启多日回放语音报警弹窗测试：播放过程中遇到捕手信号将自动触发弹窗')
        else:
            self.status.setText('已关闭多日回放语音报警弹窗测试')

    def _maybe_trigger_multiday_test_alert(self, d: dict, slot: int) -> bool:
        """多日回放播放时触发潮汐 3D 语音报警弹窗测试（含起势买点与后半场退潮识别）。"""
        day = str(d.get('day') or '')
        codes = d.get('codes') or ()
        names = d.get('names') or ()
        prices_m = d.get('prices')
        pct_m = d.get('day_pct_stock')
        vb_m = d.get('vwap_bias_stock')
        watch_indices: List[int] = []
        seen_w = set()
        for s_idx in getattr(self.plot, 'selected_stocks', ()):
            si = int(s_idx)
            if 0 <= si < len(codes) and si not in seen_w:
                seen_w.add(si)
                watch_indices.append(si)
        fav_codes = {
            str(c).strip().zfill(6)
            for c in (*getattr(self, '_tide_favorite_codes', ()), *getattr(self, '_overlay_stock_codes', ()))
            if c
        }
        if fav_codes and codes:
            for si, raw_c in enumerate(codes):
                if str(raw_c).strip().zfill(6) in fav_codes and si not in seen_w:
                    seen_w.add(si)
                    watch_indices.append(si)

        if watch_indices and prices_m is not None and pct_m is not None and vb_m is not None and 0 <= int(slot) < len(prices_m):
            try:
                from ats.fusion.catcher_alignment import evaluate_stock_ebb
                st_m = d.get('stock_structure')
                tm_m = d.get('stock_timing')
                tr_m = d.get('stock_tier')
                ph_m = d.get('stock_phase')
                s_slot = int(slot)
                ebb_hits = []
                for si in watch_indices:
                    px = float(prices_m[s_slot, si])
                    dp = float(pct_m[s_slot, si])
                    vb = float(vb_m[s_slot, si])
                    if not (np.isfinite(px) and px > 0.0 and np.isfinite(dp) and np.isfinite(vb)):
                        continue
                    col_slice = prices_m[: s_slot + 1, si]
                    fin_m = np.isfinite(col_slice) & (col_slice > 0)
                    pk_px = float(np.max(col_slice[fin_m])) if np.any(fin_m) else px
                    ipb = ((pk_px - px) / pk_px * 100.0) if (pk_px > px and pk_px > 0.0) else 0.0
                    st_v = float(st_m[s_slot, si]) if st_m is not None else 50.0
                    tm_v = float(tm_m[s_slot, si]) if tm_m is not None else 50.0
                    tr_v = int(tr_m[s_slot, si]) if tr_m is not None else 0
                    ph_v = int(ph_m[s_slot, si]) if ph_m is not None else 0
                    lvl, lbl, rsn = evaluate_stock_ebb(
                        day_pct=dp, vwap_bias=vb, structure=st_v, timing=tm_v,
                        stock_tier=tr_v, stock_phase=ph_v, intraday_pullback_pct=ipb,
                    )
                    if lvl >= 1:
                        c_str = str(codes[si]).strip().zfill(6)
                        n_str = str(names[si]).strip() if si < len(names) and names[si] else c_str
                        ebb_hits.append((c_str, n_str, px, dp, vb, lvl, lbl, rsn))
                if ebb_hits:
                    from ats.alert_notifier import AlertNotifier
                    notifier = AlertNotifier.get_instance()
                    if len(getattr(notifier, '_notify_queue', ())) < 3:
                        avg_vb = float(np.mean([h[4] for h in ebb_hits]))
                        if len(ebb_hits) >= 2 and (any(h[5] >= 2 for h in ebb_hits) or avg_vb <= -1.2):
                            last_g = self._multiday_alert_seen.get((day, 'GROUP_EBB'))
                            if last_g is None or abs(s_slot - last_g) >= 30:
                                ordered_h = sorted(ebb_hits, key=lambda h: (-h[5], h[4]))
                                names_cn = '、'.join(h[1] for h in ordered_h[:3])
                                reason = (
                                    f"主线群体退潮警报，重点关注{len(ordered_h)}只同步破均转弱，"
                                    f"包括{names_cn}，平均距均{avg_vb:+.1f}% | 回放测试 {day} {minute_label(s_slot)}"
                                )
                                notifier.notify_special_signal(
                                    code=ordered_h[0][0],
                                    name=f"群体退潮·{ordered_h[0][1]}",
                                    reason=reason,
                                    score=95.0,
                                    win_rate='回放退潮',
                                    parent=self,
                                    source='潮汐退潮预警',
                                    alert_only=True,
                                    is_force=True,
                                    silent=not self.is_voice_alert_enabled(),
                                )
                                self._multiday_alert_seen[(day, 'GROUP_EBB')] = s_slot
                                return True
                        worst = sorted(ebb_hits, key=lambda h: (-h[5], h[4]))[0]
                        w_key = (day, f'EBB:{worst[0]}')
                        last_w = self._multiday_alert_seen.get(w_key)
                        if last_w is None or abs(s_slot - last_w) >= 30:
                            prefix = '退潮破位警报' if worst[5] >= 2 else '高位退潮预警'
                            reason = (
                                f"{prefix}，{worst[1]}({worst[0]})距均{worst[4]:+.1f}%，"
                                f"当日涨幅{worst[3]:+.1f}%，{worst[7]} | 回放测试 {day} {minute_label(s_slot)}"
                            )
                            notifier.notify_special_signal(
                                code=worst[0],
                                name=worst[1],
                                reason=reason,
                                score=93.0 if worst[5] >= 2 else 88.0,
                                win_rate='回放退潮',
                                parent=self,
                                source='潮汐退潮预警',
                                alert_only=True,
                                is_force=True,
                                silent=not self.is_voice_alert_enabled(),
                            )
                            self._multiday_alert_seen[w_key] = s_slot
                            return True
            except Exception as exc:
                log.debug('多日回放退潮报警检测失败: %s', exc)

        items = getattr(self.catch_strip, 'items', None) or ()
        candidate = next(
            (it for it in items if it.get('lead_code') and it.get('shadow_label')),
            None,
        )
        if candidate is None:
            candidate = next(
                (it for it in items if it.get('lead_code') and it.get('kind') != 'PIN'),
                None,
            )
        if candidate is None:
            candidate = next((it for it in items if it.get('lead_code')), None)
        if candidate is None:
            return False

        day = str(d.get('day') or '')
        code = str(candidate['lead_code']).strip().zfill(6)
        last_slot = self._multiday_alert_seen.get((day, code))
        if last_slot is not None and abs(int(slot) - last_slot) < 30:
            return False

        try:
            from ats.alert_notifier import AlertNotifier
            notifier = AlertNotifier.get_instance()
            if len(getattr(notifier, '_notify_queue', ())) >= 3:
                return False
            name = str(candidate.get('lead_name') or code).strip()
            px = float(candidate.get('lead_px') or 0.0)
            sector = str(candidate.get('sector') or '').strip()
            badge = str(candidate.get('badge') or '潮汐捕手').strip()
            shadow = str(candidate.get('shadow_label') or '').strip()
            extra = f" · {shadow}" if shadow else ""
            band_hint = ""
            inv_hint = ""
            if px > 0:
                support = float('nan')
                codes = d.get('codes') or ()
                try:
                    s_idx = next((i for i, c in enumerate(codes) if str(c).strip().zfill(6) == code), -1)
                except Exception:
                    s_idx = -1
                if s_idx >= 0:
                    support = _metric_value(d, 'stock_support', int(slot), s_idx)
                if np.isfinite(support) and 0.85 * px <= support <= 1.02 * px:
                    lo = min(px, support)
                    hi = max(px * 1.008, lo)
                    inv = support * 0.995
                else:
                    lo = px * 0.985
                    hi = px * 1.008
                    inv = px * 0.970
                band_hint = f" | 观察带{lo:.2f}~{hi:.2f}"
                inv_hint = f" | 失效<{inv:.2f}"
            reason = (f"潮汐影子确认 | 现价{px:.2f}{band_hint}{inv_hint} | {sector} · {badge}{extra}"
                      f" | 回放测试 {day} {minute_label(int(slot))} | 仅供测试观察")
            notifier.notify_special_signal(
                code=code,
                name=name,
                reason=reason,
                score=88.0,
                win_rate="回放测试",
                parent=self,
                source="潮汐捕手",
                alert_only=True,
                is_force=True,
                silent=not self.is_voice_alert_enabled(),
            )
            self._multiday_alert_seen[(day, code)] = int(slot)
            return True
        except Exception as exc:
            log.debug('多日回放测试报警触发失败: %s', exc)
            return False

    def _sync_play_button(self, checked: bool):
        prev = self.play.blockSignals(True)
        try:
            self.play.setChecked(bool(checked))
            self.play.setText('暂停' if checked else '播放')
        finally:
            self.play.blockSignals(prev)
        self._sync_dock_suppression()

    def _on_multiday_play_toggled(self, checked: bool):
        self.animation.stop()
        if checked:
            self.follow.setChecked(False)
        else:
            self._multiday_alert_seen.clear()
        self._sync_play_button(bool(checked))

    def _multiday_closed(self, dialog):
        if self._multiday_dialog is dialog:
            self._multiday_dialog = None
            self._multiday_pending = None
            self._multiday_linked = False
            self._multiday_prefetched = None
            self._multiday_alert_seen.clear()
            if not self.animation.isActive():
                self._sync_play_button(False)
            self._sync_dock_suppression()
            if hasattr(self.source, 'prune_day_models'):
                if self.busy:
                    self._pending_prune_day_models = True
                else:
                    self._pending_prune_day_models = False
                    self.source.prune_day_models()
            if not self._closing:
                self._draw()

    def _sync_metric_to_multiday(self, *_args):
        existing = getattr(self, '_multiday_dialog', None)
        if existing is None:
            return
        try:
            from PyQt6.sip import isdeleted
            if isdeleted(existing) or not existing.isVisible():
                return
            key = self.metric_box.currentData() or 'vwap_bias'
            existing.set_metric(str(key))
        except Exception:
            pass

    def _on_multiday_metric_changed(self, metric_key):
        idx = self.metric_box.findData(metric_key)
        if idx < 0 or idx == self.metric_box.currentIndex():
            return
        self.metric_box.blockSignals(True)
        try:
            self.metric_box.setCurrentIndex(idx)
        finally:
            self.metric_box.blockSignals(False)
        self._draw()
        self._schedule_save_layout()

    def _multiday_position(self, day, slot, sector):
        index = self.day.findData(day)
        if index < 0:
            return
        self._multiday_pending = (day, int(slot), sector)
        # 无黑屏跨日切换：保留当前帧直到新日 frame 到位，避免清空 3D 画布与雷达表
        self.follow.setChecked(False)
        self.animation.stop()
        replay = getattr(self, '_multiday_dialog', None)
        replay_playing = False
        if replay is not None:
            try:
                from PyQt6.sip import isdeleted
                replay_playing = (not isdeleted(replay)) and replay.play.isChecked()
            except Exception:
                replay_playing = False
        self._sync_play_button(replay_playing)
        if self.day.currentIndex() != index:
            self.day.blockSignals(True)
            self.day.setCurrentIndex(index)
            self.day.blockSignals(False)
            self.epoch += 1
            self.status.setText(f'切换至 {day}…')
        if self._apply_multiday_position():
            self._prefetch_multiday_next()
        elif not self.busy:
            self.refresh(force=True)

    def _apply_multiday_position(self):
        pending = self._multiday_pending
        if not pending or self.frame is None or self.frame.get('day') != pending[0]:
            return False
        self._multiday_pending = None
        _day, slot, sector = pending
        self._multiday_linked = True
        self._sync_dock_suppression()
        prev_sector_block = self.sector.blockSignals(True)
        if sector in self.frame['sectors']:
            sid = self.frame['sectors'].index(sector)
            index = self.sector.findData(sid)
            if index >= 0:
                self.sector.setCurrentIndex(index)
        else:
            self.sector.setCurrentIndex(max(0, self.sector.findData(-3)))
        self.sector.blockSignals(prev_sector_block)
        self.follow.setChecked(False)
        prev_slider_block = self.slider.blockSignals(True)
        self.slider.setValue(min(max(0, slot), self.slider.maximum()))
        self.slider.blockSignals(prev_slider_block)
        self._draw(force_tables=True)
        self._status()
        return True

    def _prefetch_multiday_next(self):
        replay = self._multiday_dialog
        if self.busy or not self._multiday_linked or replay is None or not self.frame:
            return
        day = self.frame['day']
        for current, following in zip(replay.rows[:-1], replay.rows[1:]):
            if current['day'] == day:
                if following['error'] or following['day'] >= time.strftime('%Y-%m-%d'):
                    return
                target = following['day']
                if self._multiday_prefetched and self._multiday_prefetched[0] == target:
                    return
                self._multiday_prefetched = None
                self._multiday_prefetching = True
                self._start_read(target, None, True)
                return

    def _kind_filter_changed(self):
        self._rebuild_sector_combo()
        self._redraw_from_top(self.top_view)
        self.stocks_view.scrollToTop()

    def _rebuild_sector_combo(self):
        if self.frame is None:
            return
        d = self.frame
        mode = self.kind_filter.currentData() or 'all'
        kmask = _kind_mask(d, mode)
        selected_id = self.sector.currentData()
        self.sector.blockSignals(True)
        self.sector.clear()
        self.sector.addItem('全市场梯队', -3)
        self.sector.addItem('行业起势捕手', -2)
        self.sector.addItem('全市场候选', -1)
        for sid, sec_name in enumerate(d['sectors']):
            if kmask is not None and not kmask[sid]:
                continue
            self.sector.addItem(_sector_label(sec_name), sid)
            self.sector.setItemData(self.sector.count() - 1, sec_name, Qt.ItemDataRole.ToolTipRole)
        idx = self.sector.findData(selected_id) if selected_id is not None else 0
        self.sector.setCurrentIndex(max(0, idx))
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
        if raw_df is None or getattr(raw_df, 'empty', True) or 'ticktime' not in raw_df.columns:
            return None
        from ats.fusion.market_tide import _extract_live_prices, _select_live_vol_and_amt
        price = _extract_live_prices(raw_df)
        if price is None:
            return None
        # 提取 1D NumPy 轻量快照，免除主线程 5560×15 DataFrame BlockManager 复制开销
        try:
            codes = raw_df.index.astype(str).to_numpy(copy=True)
            ticks = raw_df['ticktime'].to_numpy(copy=True)
            price = np.asarray(price, dtype=np.float64).copy()
            dates = '' if np.issubdtype(ticks.dtype, np.datetime64) else _frame_trade_dates(raw_df)
            t_date = dates if isinstance(dates, str) else dates.to_numpy(copy=True)
            op_arr = np.asarray(raw_df['open'].to_numpy(copy=True), dtype=np.float64) if 'open' in raw_df.columns else None
            lo_arr = np.asarray(raw_df['low'].to_numpy(copy=True), dtype=np.float64) if 'low' in raw_df.columns else None
            # 优先读取真实成交量列 vol，避免把 calc_indicators 虚拟量比 volume 当作成交量
            v_col, a_col = _select_live_vol_and_amt(raw_df.columns)
            vo_arr = np.asarray(raw_df[v_col].to_numpy(copy=True), dtype=np.float64) if v_col else None
            am_arr = np.asarray(raw_df[a_col].to_numpy(copy=True), dtype=np.float64) if a_col else None
            lc_col = next((c for c in ('last_close', 'lastp1d', 'llastp', 'pre_close') if c in raw_df.columns), None)
            lc_arr = np.asarray(raw_df[lc_col].to_numpy(copy=True), dtype=np.float64) if lc_col else None
            return _LiveQuoteBatch(
                codes=codes,
                ticktime=ticks,
                price=price,
                trade_date=t_date,
                open=op_arr,
                low=lo_arr,
                volume=vo_arr,
                amount=am_arr,
                last_close=lc_arr,
            )
        except Exception:
            cols = [
                c
                for c in (
                    'ticktime', 'trade', 'now', 'close', 'price', 'buy', 'b1', 'b1_p',
                    'open', 'low', 'high',
                    'volume', 'vol', 'vol_ratio', 'amount', 'amount_yuan',
                    'trade_date', 'dt', 'last_close', 'lastp1d', 'llastp', 'pre_close',
                )
                if c in raw_df.columns
            ]
            safe_df = raw_df[cols].copy()
            safe_df.attrs = dict(getattr(raw_df, 'attrs', {}) or {})
            return safe_df

    def _is_live_day_stale(self, req_day: str = '') -> bool:
        """最新交易日跟随模式下，若当前帧为空或仍停留在上一交易日且今日已进入交易时段，返回 True。"""
        if req_day or getattr(self, '_multiday_linked', False):
            return False
        follow_btn = getattr(self, 'follow', None)
        if follow_btn is not None and not follow_btn.isChecked():
            return False
        if not self._is_market_active():
            return False
        now_local = time.localtime()
        today = time.strftime('%Y-%m-%d', now_local)
        try:
            from JohnsonUtil import commonTips as cct
            if hasattr(cct, 'get_day_istrade_date') and not cct.get_day_istrade_date(today):
                return False
        except Exception:
            if now_local.tm_wday >= 5:
                return False
        frame = self.frame
        if frame is None:
            return True
        if str(frame.get('day') or '')[:10] >= today:
            return False
        # 仅当宿主行情或当前系统时钟已进入竞价定盘/连续交易窗口(09:25~15:05)，才判定旧日帧为跨日滞后并穿透同 rev 节流
        hhmm = now_local.tm_hour * 100 + now_local.tm_min
        if not (925 <= hhmm <= 1505):
            return False
        return self._last_ingested_rev is None or self.is_hidden_state or (time.monotonic() - self._last_heartbeat_ts) >= 3.0

    def rollover_for_new_trading_day(self, target_day: str) -> bool:
        """盘前跨交易日重置：清理旧 rev/心跳/水位映射与旧日模型并立即调度一次强刷。"""
        d_str = str(target_day or '')[:10]
        if not d_str or self._closing:
            return False
        if getattr(self, '_rolled_trade_day', '') == d_str:
            return False
        self._rolled_trade_day = d_str
        self._last_ingested_rev = None
        self._last_heartbeat_ts = 0.0
        self._read_error = ''
        req_day = self.day.currentData() or '' if hasattr(self, 'day') else ''
        if not req_day and not getattr(self, '_multiday_linked', False):
            if self.frame is not None and str(self.frame.get('day') or '')[:10] < d_str:
                try:
                    self._live_water_history.clear()
                except Exception:
                    pass
                self._multiday_alert_seen.clear()
        if self.source is not None and hasattr(self.source, 'prune_day_models'):
            if self.busy:
                self._pending_prune_day_models = True
            else:
                try:
                    self.source.prune_day_models(keep_day=d_str)
                except Exception:
                    pass
        if hasattr(self, 'timer'):
            target_ms = self._refresh_interval_ms()
            if self.timer.interval() != target_ms:
                self.timer.setInterval(target_ms)
            if (self.isVisible() or self.is_hidden_state or self._stock_catch_active_or_docked()) and not self.timer.isActive():
                self.timer.start()
        if self.isVisible() or self.is_hidden_state or self._stock_catch_active_or_docked():
            QTimer.singleShot(100, lambda: self.refresh(force=True))
        return True

    def on_ipc_frame_updated(self, revision: Optional[int] = None) -> None:
        """合并最新版本通知，读任务繁忙时保留下一次刷新；磁吸隐藏但跨日滞后时也立即唤醒切日。"""
        if self._closing:
            return
        req_day = self.day.currentData() or '' if hasattr(self, 'day') else ''
        day_stale = self._is_live_day_stale(req_day)
        if not day_stale and ((not self.isVisible() or self.is_hidden_state) and not self._stock_catch_visible()):
            return
        if not day_stale and revision is not None and self.frame is not None and revision == self._last_ingested_rev:
            return
        if day_stale and hasattr(self, 'timer'):
            target_ms = self._refresh_interval_ms()
            if self.timer.interval() != target_ms:
                self.timer.setInterval(target_ms)
        self._ipc_refresh_pending = True
        if not self.busy and not self._ipc_debounce_timer.isActive():
            self._ipc_debounce_timer.start()

    def refresh(self, *, force: bool = False):
        if self._closing or self.busy or not (self.isVisible() or self.is_hidden_state or self._stock_catch_active_or_docked()):
            return
        target_ms = self._refresh_interval_ms()
        if self.timer.interval() != target_ms:
            self.timer.setInterval(target_ms)
        self._ipc_refresh_pending = False

        req_day = self.day.currentData() or ''
        self._recover_stalled_quotes(req_day)
        if not force and self._multiday_linked and req_day and req_day < time.strftime('%Y-%m-%d'):
            # 回放历史日只由游标请求帧，避免定时刷新占用跨日预读所用的同一数据源。
            return
        prefetched = self._multiday_prefetched
        if self._multiday_pending and prefetched and prefetched[0] == req_day:
            self._multiday_prefetched = None
            if prefetched[2] is not None and prefetched[2].get('day') == req_day and not prefetched[3]:
                self.active_request = self.epoch
                self._received(prefetched)
                return

        cur_rev = None
        if self._revision_provider is not None:
            try:
                cur_rev = int(self._revision_provider())
            except Exception:
                cur_rev = None

        now_mono = time.monotonic()
        day_stale = self._is_live_day_stale(req_day)
        opening_auction_ready = (
            self.frame is not None
            and not req_day
            and int(self.frame.get('latest', -1)) < 0
            and int(self.frame.get('auction_quote', (-1, 0))[0]) >= 0
            and (time.time() - float(self.frame.get('start', 0))) >= CONTINUOUS_OPEN
        )
        if (
            self.frame is not None
            and not force
            and not day_stale
            and not opening_auction_ready
            and cur_rev is not None
            and cur_rev == self._last_ingested_rev
        ):
            # 非交易期帧版本未变且无读取错误/日切需求：彻底休眠，不穿透线程池读取
            if (
                not self._is_market_active()
                and not self._read_error
                and not day_stale
                and (not req_day or self.frame.get('day') == req_day)
            ):
                return
            # 帧版本未变更：隐藏态放宽心跳穿透避免频繁唤醒后台线程池；可见态保持 6s 心跳并同步最新宿主帧
            hb_sec = (
                max(45.0, self._docked_refresh_interval_ms() / 1000.0)
                if self.is_hidden_state
                else 6.0
            )
            if (now_mono - self._last_heartbeat_ts) < hb_sec:
                if self.isVisible() and not self.is_hidden_state:
                    self._status()
                    self._update_stock_catch()
                return
            safe_df = None if self.is_hidden_state else self._read_host_df()
            self._last_heartbeat_ts = now_mono
        else:
            if self.is_hidden_state and not (day_stale or force or self._is_market_active() or (cur_rev is not None and cur_rev != self._last_ingested_rev)):
                safe_df = None
            else:
                safe_df = self._read_host_df()
            self._last_heartbeat_ts = now_mono

        need_snapshot = bool(self._read_error) or day_stale or self.frame is None or (req_day and self.frame.get('day') != req_day)
        self._start_read(req_day, safe_df, need_snapshot, revision=cur_rev if safe_df is not None else None)

    def _recover_stalled_quotes(self, requested_day):
        frame = self.frame
        if self._recover_quotes_cb is None or requested_day or not self.follow.isChecked():
            return
        now = time.time()
        local = time.localtime(now)
        clock = time.strftime('%H:%M:%S', local)
        current_day = frame is not None and frame['day'] == time.strftime('%Y-%m-%d', local)
        if '09:25:30' <= clock < '09:30:00':
            if not current_day or frame.get('auction_quote', (-1, 0))[0] < 0:
                self._recover_quotes_cb()
            return
        if not ('09:31:30' <= clock <= '11:30:00' or '13:01:30' <= clock < '15:00:00'):
            return
        last_quote = frame.get('last_live_quote', -1) if current_day else -1
        if last_quote < 0 or now - frame['start'] - last_quote >= 90:
            self._recover_quotes_cb()

    def _start_read(self, req_day, safe_df, need_snapshot, *, revision=None):
        self.busy = True
        self.active_request = self.epoch
        self._active_read_revision = revision
        self._job = _Read(
            self.source,
            req_day,
            safe_df,
            self.result,
            force_snapshot=bool(need_snapshot),
        )
        QThreadPool.globalInstance().start(self._job)

    def _received(self, payload):
        try:
            from PyQt6.sip import isdeleted
            if isdeleted(self):
                return
        except Exception:
            pass
        self.busy = False
        self._job = None
        revision, self._active_read_revision = self._active_read_revision, None
        prefetching = self._multiday_prefetching
        self._multiday_prefetching = False
        if self._closing:
            if self.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose):
                self.source.release_memory()
            return
        if (
            getattr(self, '_pending_prune_day_models', False)
            and self._multiday_dialog is None
            and hasattr(self.source, 'prune_day_models')
        ):
            self._pending_prune_day_models = False
            self.source.prune_day_models()
        docked = self.is_hidden_state
        if not (self.isVisible() or docked or self._stock_catch_active_or_docked()):
            return
        if self._ipc_refresh_pending and not self._ipc_debounce_timer.isActive():
            self._ipc_debounce_timer.start()
        requested, dates, frame, error = payload
        if prefetching:
            pending = self._multiday_pending
            if self._multiday_linked or pending:
                self._multiday_prefetched = payload
            if pending or self.active_request != self.epoch:
                self.refresh(force=True)
            return
        if self.active_request != self.epoch:
            self.refresh(force=True)
            return
        self._read_error = error
        if error:
            self._status()
            self._update_stock_catch()
            return
        if revision is not None:
            self._last_ingested_rev = revision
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
            if prior is None or self.follow.isChecked():
                self.slider.setValue(self.slider.maximum())
            self.slider.blockSignals(False)
            try:
                is_live_today = (
                    str(frame.get('day') or '') == time.strftime('%Y-%m-%d')
                    and (not self._multiday_linked)
                    and (not requested or self.follow.isChecked())
                )
                from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                align_eng = CatcherAlignmentEngine.get_instance()
                codes_d = frame.get('codes') or ()
                watched_codes = {
                    str(c).strip().zfill(6)
                    for c in (*getattr(self, '_tide_favorite_codes', ()), *getattr(self, '_overlay_stock_codes', ()))
                    if c
                }
                try:
                    from ats.fusion.tide_exhaustion_sprint import load_position_blk_codes
                    watched_codes.update(load_position_blk_codes())
                except Exception:
                    pass
                for s_idx in getattr(self.plot, 'selected_stocks', ()):
                    si = int(s_idx)
                    if 0 <= si < len(codes_d):
                        watched_codes.add(str(codes_d[si]).strip().zfill(6))
                align_res = align_eng.update_tide_frame(
                    frame,
                    int(frame.get('latest', 0)),
                    is_replay=not is_live_today,
                    watched_codes=watched_codes,
                )
                if is_live_today:
                    from ats.fusion.catcher_broadcaster import CatcherBroadcaster
                    bc = CatcherBroadcaster.get_instance()
                    bc.process_updates(
                        align_res.get('rotation_events', ()),
                        align_res.get('stock_transitions', ()),
                        align_eng,
                        ebb_events=align_res.get('ebb_events', ()),
                        ecology_handoff_events=align_res.get('ecology_handoff_events', ()),
                        v3_kinetic_events=align_res.get('v3_kinetic_events', ()),
                        exhaustion_sprint_events=align_res.get('exhaustion_sprint_events', ()),
                        main_uptrend_events=align_res.get('main_uptrend_events', ()),
                        parent=self,
                    )
                    bc.tick_hot_rank_broadcast(align_eng, parent=self)
            except Exception:
                log.debug('潮汐对齐与持续播报刷新异常', exc_info=True)
            applied = self._apply_multiday_position()
            if self.isVisible() and not docked:
                if getattr(self.plot, '_interacting', False):
                    self._refresh_pending_after_lod = True
                elif not applied:
                    self._draw()
            else:
                self._update_stock_catch()
        else:
            self._update_stock_catch()
        if self.isVisible() and not docked:
            self._status()
        elif frame is not None:
            self._update_market_window_title(frame, self.slider.value())
        if frame is not None:
            if not requested or (self.follow.isChecked() and dates and frame.get('day') == dates[0]):
                self._push_frame_to_multiday(frame)
            self.day_ready.emit(str(frame.get('day', '')))
        if frame is not None and applied:
            self._prefetch_multiday_next()

    def _push_frame_to_multiday(self, frame):
        existing = getattr(self, '_multiday_dialog', None)
        if existing is None or frame is None:
            return
        try:
            from PyQt6.sip import isdeleted
            if isdeleted(existing) or not existing.isVisible():
                return
            existing.ingest_live_frame(frame)
        except Exception:
            pass

    @staticmethod
    def _quote_mode(frame, slot):
        if frame['latest'] < 0:
            return '等待分钟行情'
        now = time.time()
        local_now = time.localtime(now)
        if frame['day'] != time.strftime('%Y-%m-%d', local_now) or time.strftime('%H:%M', local_now) >= '15:00':
            return '盘后回放'
        if slot < frame['latest']:
            return '盘中回放'
        live_quote = frame.get('last_live_quote', frame['last_quote'] if frame.get('live') else -1)
        if live_quote < 0:
            return '等待实时行情'
        if slot == 0 and 0 <= int(frame.get('last_quote', -1)) < CONTINUOUS_OPEN:
            return '集合竞价参考'
        return '行情滞后' if now - frame['start'] - live_quote > 300 else '盘中行情'

    def _status(self):
        if self._read_error:
            self.status.setText('行情读取失败 · ' + self._read_error)
            self._last_status_sig = ('error', self._read_error)
            return
        if self.frame is None:
            return
        d = self.frame
        cur_slot = self.slider.value()
        self._last_status_sig = (
            d.get('day'), d.get('latest'), d.get('last_quote'), d.get('last_live_quote'),
            cur_slot, self._read_error, d.get('cache_error'),
        )
        cache_note = f" · {d['cache_error']}" if d.get('cache_error') else ''
        if d['latest'] < 0:
            auction_stamp, auction_count = d.get('auction_quote', (-1, 0))
            if auction_stamp >= 0:
                clock = time.strftime('%H:%M:%S', time.localtime(d['start'] + auction_stamp))
                self.status.setText(f"{d['day']} · 集合竞价参考 · ATS 报价 {clock} · {auction_count} 股 · 等待连续竞价分钟行情{cache_note}")
                self._update_market_window_title(d, 0, mode='集合竞价参考')
                return
            self.status.setText(d['day'] + ' · 缺少可见分钟行情' + cache_note)
            return
        quote = d['start'] + d['last_quote']
        mode = self._quote_mode(d, self.slider.value())
        live_quote = d.get('last_live_quote', -1)
        live_note = (f" · 实时报价 {time.strftime('%H:%M:%S', time.localtime(d['start'] + live_quote))}"
                     if live_quote >= 0 and live_quote != d['last_quote'] else '')
        mv = int(d['market_valid'][self.slider.value()]) if d.get('market_valid') is not None else 0
        opening_note = ' · 等待当日采样' if self._multiday_linked and not mv and self.slider.value() < REPLAY_OPENING_MINUTES else ''
        tdx_label = (f" · TDX {str(d.get('tdx_captured_at'))[:10]}" if d.get('tdx_captured_at') else
                     ' · 通达信名册等待可用于该日的快照' if d.get('tdx_enabled') else '')
        rot_note = ''
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            rot_txt = eng.get_latest_rotation_text()
            st_info = eng.get_stats(d.get('day', ''))
            if st_info.get('total', 0) > 0:
                rot_note += f" · 跟踪{st_info['total']}股(留强{st_info['active_strong']} · 胜率{st_info['win_rate']:.0f}% · 均盈{st_info['avg_return_pct']:+.1f}%)"
            if rot_txt:
                rot_note += f" · {rot_txt}"
            cur_slot = self.slider.value()
            nvr_arr = d.get('market_water_norm_vr')
            wp_arr = d.get('market_wave_phase')
            if nvr_arr is not None and 0 <= cur_slot < len(nvr_arr) and np.isfinite(nvr_arr[cur_slot]):
                from ats.fusion.tide_water_and_race import WAVE_SHORT_LABELS
                wp_i = int(wp_arr[cur_slot]) if (wp_arr is not None and 0 <= cur_slot < len(wp_arr)) else 0
                rot_note += f" · 💧水量{float(nvr_arr[cur_slot]):.2f}x({WAVE_SHORT_LABELS.get(wp_i, '震荡轮动')})"
            v3_sum = eng.get_v3_market_summary(frame=d, slot=cur_slot)
            if v3_sum.get('handoff_text'):
                rot_note += f" · {v3_sum['handoff_text']}"
        except Exception:
            pass
        self.status.setText(
            f"{d['day']} · {mode} · 分钟缓存{' + ATS 报价' if live_quote >= 0 or d['live'] else ''}{cache_note} · "
            f"最近报价 {time.strftime('%H:%M:%S', time.localtime(quote))}{live_note} · "
            f"有效 {mv} 股{opening_note} · 当日采样 {d.get('sample_minutes', '—')}/{len(MINUTES)}分 "
            f"{d.get('sample_stocks', '—')}/{d.get('sample_total', '—')}股 · 参考名册 {d['roster']}{tdx_label}{rot_note}"
        )
        self.status.setToolTip(f"{d.get('sector_source', '竞价快照概念名册')} · "
                               f"{d.get('industry_source', '行业来源未确认')} · "
                               f"{d.get('sector_change_basis', '有效成分股等权平均')} · 采样为实际有记录的分钟/股票，非逐笔完整率 · F整理/Q显隐")
        self._update_market_window_title(d, self.slider.value(), mode=mode, mv=mv)

    def _update_market_window_title(self, d: dict, slot: int, *, mode: Optional[str] = None, mv: Optional[int] = None):
        if mv is None:
            mv = int(d['market_valid'][slot]) if d.get('market_valid') is not None and 0 <= slot < len(d['market_valid']) else 0
        summary_parts: List[str] = []
        up_r = d.get('market_up_ratio')
        avg_r = d.get('market_avg_pct')
        up_v = float(up_r[slot]) if up_r is not None and 0 <= slot < len(up_r) and np.isfinite(up_r[slot]) else float('nan')
        avg_v = float(avg_r[slot]) if avg_r is not None and 0 <= slot < len(avg_r) and np.isfinite(avg_r[slot]) else float('nan')
        if np.isfinite(up_v) and np.isfinite(avg_v):
            summary_parts.append(f"涨{up_v:.0f}% 均{avg_v:+.2f}%")
        elif np.isfinite(up_v):
            summary_parts.append(f"涨{up_v:.0f}%")
        else:
            dp_mat = d.get('day_pct_stock')
            if dp_mat is not None and 0 <= slot < dp_mat.shape[0]:
                dp_row = dp_mat[slot]
                fin = dp_row[np.isfinite(dp_row)]
                if len(fin):
                    summary_parts.append(f"涨{float((fin > 0.0).mean() * 100.0):.0f}% 均{float(fin.mean()):+.2f}%")
        if not summary_parts:
            summary_parts.append(mode or '行情')
        new_title = f"全局资金潮汐 · VWAP水平尺 3D 地形与板块轮动雷达 | {' '.join(summary_parts)} (共 {mv} 只)"
        if new_title != self._last_window_title:
            self._last_window_title = new_title
            self.setWindowTitle(new_title)

    def _follow(self, checked):
        if checked:
            linked = self._multiday_linked
            self._multiday_pending = None
            self._multiday_linked = False
            self._multiday_prefetched = None
            replay = getattr(self, '_multiday_dialog', None)
            if replay is not None:
                try:
                    from PyQt6.sip import isdeleted
                    if not isdeleted(replay) and replay.play.isChecked():
                        replay.play.setChecked(False)
                except Exception:
                    pass
            self.play.setChecked(False)
            if self.day.currentData():
                self.day.setCurrentIndex(0)
                return
            at_tail = self.slider.value() == self.slider.maximum()
            self.slider.setValue(self.slider.maximum())
            if linked and at_tail:
                self._draw()
            self._sync_dock_suppression()
        self._update_stock_catch()

    def _play(self, checked):
        self.play.setText('暂停' if checked else '播放')
        replay = getattr(self, '_multiday_dialog', None)
        if replay is not None and (self._multiday_linked or (not checked and replay.play.isChecked())):
            try:
                from PyQt6.sip import isdeleted
                if not isdeleted(replay) and replay.isVisible():
                    self.animation.stop()
                    if checked:
                        self.follow.setChecked(False)
                    if replay.play.isChecked() != bool(checked):
                        replay.play.setChecked(bool(checked))
                    return
            except Exception:
                pass
        if checked:
            self.follow.setChecked(False)
            if self.slider.value() == self.slider.maximum():
                self.slider.setValue(0)
            self.animation.start()
        else:
            self.animation.stop()
        self._sync_dock_suppression()

    def _step(self):
        if self.slider.value() >= self.slider.maximum():
            self.play.setChecked(False)
        else:
            self.slider.setValue(self.slider.value() + 1)

    def _build_sector_rows(self, d: dict, t: int, mode: str, metric_mode: str) -> List[Tuple[int, int]]:
        if self._sector_preset == 'catch':
            kw = self.search_edit.text().strip().lower()
            return [(int(item['sid']), rank) for rank, item in enumerate(self.catch_strip.items, 1)
                    if not kw or kw in d['sectors'][int(item['sid'])].lower()]
        mat, _ = _metric_matrix(d, metric_mode, t)
        kmask = _kind_mask(d, mode)
        vals = mat[t]
        smat = d.get('sector_score')
        scores = discovery_rank(d, 'sector', t, slice(None)) if smat is not None else vals
        by_structure = self._sector_sort_col in (8, 9)
        day_vals = d['day_pct'][t] if d.get('day_pct') is not None else None
        heat_vals = d['heat'][t] if d.get('heat') is not None else None
        fallback_vals = day_vals if (day_vals is not None and np.isfinite(day_vals).any()) else heat_vals
        base = np.where(np.isfinite(scores), scores, -np.inf) if by_structure else (
            np.where(np.isfinite(vals), vals, fallback_vals) if fallback_vals is not None else vals
        )
        has_fallback = np.isfinite(fallback_vals) if fallback_vals is not None else False
        valid = np.isfinite(vals) | has_fallback | (by_structure & np.isfinite(scores))
        if kmask is not None:
            valid_ids = np.flatnonzero(valid & kmask)
        else:
            valid_ids = np.flatnonzero(valid)
        if not len(valid_ids):
            return []

        rank_order = valid_ids[np.argsort(-base[valid_ids], kind='stable')]

        kw = self.search_edit.text().strip().lower()
        if kw:
            secs = d['sectors']
            cand = np.array([int(sid) for sid in rank_order if kw in secs[int(sid)].lower()], dtype=np.int32)
        else:
            cand = rank_order
        if not len(cand):
            return []

        col = self._sector_sort_col
        desc = self._sector_sort_desc

        # 缩量预设下：优先筛选正涨幅或站稳水尺的偏强板块，排除弱势阴跌无量干扰
        if self._sector_preset == 'shrink' and col == 6 and not desc:
            dp_m = d.get('day_pct')
            vr_m = d.get('vol_ratio')
            if vr_m is not None:
                vr_c = vr_m[t, cand]
                dp_c = dp_m[t, cand] if dp_m is not None else np.zeros(len(cand))
                strong_mask = np.isfinite(vr_c) & np.isfinite(dp_c) & (dp_c >= 0.0) & (vals[cand] >= -0.25)
                if strong_mask.any():
                    cand = cand[strong_mask]

        if col in (2, 8) and desc:
            sorted_cand = cand
        elif col == 1:
            secs = d['sectors']
            keys = np.array([_sector_label(secs[int(sid)]) for sid in cand])
            order = np.argsort(keys, kind='stable')
            if desc:
                order = order[::-1]
            sorted_cand = cand[order]
        elif col == 11:
            raw_v = np.array([_sector_sample_amount(d, t, int(sid)) for sid in cand])
            safe_v = np.where(np.isfinite(raw_v), raw_v, -1e9 if desc else 1e9)
            sorted_cand = cand[np.argsort(-safe_v if desc else safe_v, kind='stable')]
        else:
            smat_map = {
                2: mat,
                3: d.get('day_pct'),
                4: d.get('lift'),
                5: d.get('sustain'),
                6: d.get('vol_ratio'),
                7: d.get('breadth'),
                8: d.get('sector_score'),
                9: d.get('sector_tier'),
                10: d.get('flow'),
            }
            smat = smat_map.get(col, mat)
            if smat is not None:
                raw_v = scores[cand] if col == 8 else smat[t, cand].astype(np.float64, copy=False)
                if col == 9:
                    raw_v = np.array([0, 5, 6, 4, 2, 1])[raw_v.astype(int)]
                safe_v = np.where(np.isfinite(raw_v), raw_v, -1e9 if desc else 1e9)
                order = np.argsort(-safe_v if desc else safe_v, kind='stable')
                sorted_cand = cand[order]
            else:
                sorted_cand = cand

        return [(sid, rank if col != 1 else 0) for rank, sid in enumerate(sorted_cand.tolist(), 1)]

    def _draw(self, *args, force_tables=False, skip_stock_catch=False):
        if self.frame is None:
            return
        d = self.frame
        t = self.slider.value()
        k_val = self.sector.currentData()
        k = int(k_val) if k_val is not None else -1
        mode = self.kind_filter.currentData() or 'all'
        metric_mode = self.metric_box.currentData() or 'vwap_bias'
        render_style = self.style_box.currentData() or 'surface'

        last_q = int(d.get('last_quote', -1))
        if t == 0 and int(d.get('latest', -1)) == 0 and 0 <= last_q < CONTINUOUS_OPEN:
            auc_clock = time.strftime('%H:%M', time.localtime(float(d['start']) + last_q))
            self.clock.setText(f'{auc_clock} 竞价')
        else:
            self.clock.setText(minute_label(t))
        replay = self._multiday_dialog if self._multiday_linked else None
        terrain = replay.terrain(d, metric_mode) if replay is not None else None
        previous_day = _replay_previous_day(terrain, t) if replay is not None else None
        market_counts = d.get('market_valid')
        opening_gap = previous_day is not None and market_counts is not None and market_counts[t] <= 0
        show_live_water = self.live_water_btn.isChecked() and replay is None
        water = None
        if show_live_water:
            water_metric = metric_mode if metric_mode in LIVE_WATER_METRICS else 'vwap_bias'
            water = self._live_water_history.terrain(d, water_metric, self.live_water_days_box.currentData())
            if metric_mode in LIVE_WATER_METRICS:
                terrain = water
            message = self._live_water_history.status(water)
            if metric_mode not in LIVE_WATER_METRICS:
                message += ' · 地形叠加请切换 VWAP 或当日潮汐'
            if market_counts is not None and market_counts[t] <= 0:
                message += f" · {d['day']} 当日缺样"
            self._show_live_water_status(True, message)
        else:
            self._show_live_water_status(False)
        self.plot.show_frame(d, t, k, mode, metric_mode, render_style, replay=terrain)
        self._sync_plot_overlays(d)
        if not skip_stock_catch:
            self._update_stock_catch()

        # 交互拖拽（3D 旋转 / 时间轴滑块）期间优先保障 60fps 渲染，重型标题/捕手/双表推迟至 lod_finished 瞬间同步
        if not force_tables and self.plot._interacting:
            return
        self._update_market_window_title(d, t)
        status_sig = (
            d.get('day'), d.get('latest'), d.get('last_quote'), d.get('last_live_quote'),
            t, self._read_error, d.get('cache_error'),
        )
        if status_sig != self._last_status_sig:
            self._status()
        self._last_table_sync_ts = time.monotonic()

        self.catch_strip.set_frame(d, t, k, _kind_mask(d, mode), pinned_tracks=self.pinned_tracks,
                                   reference_day=previous_day)
        self.catch_strip.set_replay(replay.terrain(d, 'tide_level') if replay is not None and terrain is not None else None)
        if (replay is not None and getattr(replay, 'play', None) is not None and replay.play.isChecked()
                and getattr(replay, 'test_alert_btn', None) is not None and replay.test_alert_btn.isChecked()):
            self._maybe_trigger_multiday_test_alert(d, t)
        self.plot.reference_sector_ids = {int(item['sid']) for item in self.catch_strip.items if item.get('reference')}
        auto_highlights = [
            int(item['sid']) for item in self.catch_strip.items
            if 0 <= int(item.get('sid', -1)) < len(d['sectors'])
        ]
        self.plot.set_highlighted_sectors(auto_highlights[:5])

        kw = self.search_edit.text().strip().lower()
        catch_sig = tuple(item['sid'] for item in self.catch_strip.items) if self._sector_preset == 'catch' else ()
        sector_sig = (id(d), d.get('version', 0), t, mode, metric_mode, self._sector_preset,
                      self._sector_sort_col, self._sector_sort_desc, kw, catch_sig, previous_day,
                      id(water), id(terrain))
        if sector_sig != self._last_sector_sig:
            sector_rows = self._build_sector_rows(d, t, mode, metric_mode)
            if (not sector_rows and self._sector_preset in ('all', '')
                    and market_counts is not None and market_counts[t] <= 0):
                keep = _kind_mask(d, mode)
                if water is not None and np.any(water.reference_ticks >= 0):
                    cand_sids = np.flatnonzero(water.reference_ticks >= 0)
                    sector_rows = [(int(sid), 0) for sid in cand_sids
                                   if (keep is None or keep[sid]) and (not kw or kw in d['sectors'][sid].lower())]
                else:
                    fallback_mat = terrain.values if terrain is not None else _metric_matrix(d, metric_mode, t)[0]
                    fallback_end = min(
                        self.plot._plot_slot if terrain is not None else t,
                        len(fallback_mat) - 1,
                    )
                    if fallback_mat is not None and fallback_end >= 0:
                        hist_slice = fallback_mat[:fallback_end + 1]
                        obs_mask = np.isfinite(hist_slice)
                        seen_sids = obs_mask.any(axis=0)
                        if keep is not None and len(keep) == len(seen_sids):
                            seen_sids &= keep
                        cand_sids = np.flatnonzero(seen_sids)
                        if len(cand_sids):
                            last_rows = hist_slice.shape[0] - 1 - np.argmax(obs_mask[::-1, cand_sids], axis=0)
                            last_vals = hist_slice[last_rows, cand_sids]
                            order = np.argsort(-np.nan_to_num(last_vals, nan=-1e9), kind='stable')
                            sector_rows = [
                                (int(cand_sids[idx]), 0)
                                for idx in order
                                if not kw or kw in d['sectors'][int(cand_sids[idx])].lower()
                            ]
            ref_time = ''
            if not kw and self.top.rows and self.top.metric_mode == metric_mode and (opening_gap or not sector_rows):
                ref_time = _replay_reference_time(self.top.data_frame, self.top.slot, previous_day)
            self._sector_replay_status.setText(f'板块雷达 · 前日参考 {ref_time}' if ref_time else '')
            self._sector_replay_status.setVisible(bool(ref_time))
            self.top_view.setEnabled(not ref_time)
            if ref_time:
                sector_rows = None
            self._syncing_table_sel = True
            try:
                if sector_rows is not None:
                    self.top.set_frame(d, t, sector_rows, metric_mode, water=water)
                if k >= 0 and sector_rows:
                    for r_i, (r_sid, _rk) in enumerate(sector_rows):
                        if r_sid == k:
                            idx_s = self.top.index(r_i, 0)
                            self.top_view.selectionModel().setCurrentIndex(
                                idx_s,
                                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                            )
                            break
            finally:
                self._syncing_table_sel = False
            self._last_sector_sig = sector_sig
            if sector_rows is not None:
                self.plot.flat_sector_ids = [sid for sid, _ in sector_rows]
            elif self.top.rows:
                self.plot.flat_sector_ids = [int(sid) for sid, _ in self.top.rows if 0 <= int(sid) < len(d['sectors'])]
            if self.plot.render_style == 'flat':
                self.plot.update()

        stock_sig = (id(d), d.get('version', 0), t, k, mode, self._stock_sort_col, self._stock_sort_desc,
                     previous_day, self._located_stock_code)
        if stock_sig == self._last_stock_sig:
            return
        self._last_stock_sig = stock_sig

        # 选中板块摘要胶囊
        if 0 <= k < len(d['sectors']):
            mat, _ = _metric_matrix(d, metric_mode, t)
            hv = float(mat[t, k]) if np.isfinite(mat[t, k]) else float('nan')
            lf = float(d['lift'][t, k]) if d.get('lift') is not None and np.isfinite(d['lift'][t, k]) else float('nan')
            vr = float(d['vol_ratio'][t, k]) if d.get('vol_ratio') is not None and np.isfinite(d['vol_ratio'][t, k]) else float('nan')
            sus = int(d['sustain'][t, k]) if d.get('sustain') is not None else 0
            br = float(d['breadth'][t, k]) if np.isfinite(d['breadth'][t, k]) else float('nan')
            cnt = int(d['count'][t, k])
            sz = int(d['sizes'][k])
            h_s = f'{hv:+.2f}' if np.isfinite(hv) else '—'
            l_s = f'+{lf:.1f}%' if np.isfinite(lf) else '—'
            v_s = f'{vr:.2f}x' if np.isfinite(vr) else '—'
            b_s = f'{br:.0f}%' if np.isfinite(br) else '—'
            tier = int(_metric_value(d, 'sector_tier', t, k, 0))
            self.sector_summary.setText(f"{SECTOR_TIERS[tier]} · {cnt}/{sz}")
            self.sector_summary.setToolTip(f'尺 {h_s} · 弹 {l_s} · 采样活跃比 {v_s} · 持 {sus}m · 涨 {b_s}')
        else:
            summary = {-3: '起势 / 承接 / 延续', -2: '行业独立席位 · 近5分钟'}
            self.sector_summary.setText(summary.get(k, '全市场观察'))
            self.sector_summary.setToolTip('')

        if 0 <= k < len(d['groups']):
            ids = d['groups'][k]
        elif d.get('stock_first') is not None:
            if k == -3 and d.get('stock_tier') is not None:
                ids = np.flatnonzero(np.isin(d['stock_tier'][t], (1, 2, 3, 6)))
                if len(ids) == 0 and t > 0:
                    for back in range(t - 1, -1, -1):
                        prev_ids = np.flatnonzero(np.isin(d['stock_tier'][back], (1, 2, 3, 6)))
                        if len(prev_ids):
                            ids = prev_ids
                            break
            elif k == -2 and mode != 'concept':
                lanes = industry_launch_candidates(d, t)
                if lanes:
                    ids = np.unique(np.concatenate(list(lanes.values())))
                else:
                    ids = np.flatnonzero((d['stock_first'][t] >= 0) & np.isfinite(d['stock_score'][t]))
                    self.sector_summary.setText('等待新起势 · 市场候选')
            else:
                active = recent_launches(d, t) if k == -2 else d['stock_first'][t] >= 0
                ids = np.flatnonzero(active & np.isfinite(d['stock_score'][t]))
            mask = _kind_mask(d, mode)
            if mask is not None:
                groups = [g for g, keep in zip(d['groups'], mask) if keep]
                members = np.unique(np.concatenate(groups)) if groups else np.array([], dtype=int)
                ids = ids[np.isin(ids, members, assume_unique=True)]
        else:
            ids = np.array([], dtype=int)
        ref_time = ''
        if len(self.stocks.ids) and not self._located_stock_code and (opening_gap or (k < 0 and not len(ids))):
            ref_time = _replay_reference_time(self.stocks.data_frame, self.stocks.slot, previous_day)
        self.stocks_view.setEnabled(not ref_time)
        self.pin_cur_btn.setEnabled(not ref_time)
        self.detail_btn.setEnabled(not ref_time)
        if ref_time:
            self.sector_summary.setText(f'前日参考 {ref_time}')
            self.sector_summary.setToolTip('')
            return
        if len(ids):
            scol = self._stock_sort_col
            sdesc = self._stock_sort_desc
            if scol == 0:
                keys = np.array([d['codes'][int(i)] for i in ids])
                order = np.argsort(keys, kind='stable')
            elif scol == 1:
                keys = np.array([d['names'][int(i)] for i in ids])
                order = np.argsort(keys, kind='stable')
            elif scol == 6:
                ranked_ids = _stock_order(d, t, ids, k if k >= 0 else None)
                if not sdesc:
                    ranked_ids = ranked_ids[::-1]
                ids = np.r_[ranked_ids, ids[~np.isin(ids, ranked_ids, assume_unique=True)]]
                order = np.arange(len(ids))
            else:
                mat_map = {
                    2: d.get('prices'),
                    3: d.get('day_pct_stock'),
                    4: d.get('vwap_bias_stock'),
                    5: d.get('amounts'),
                    7: d.get('stock_tier'),
                }
                smat = mat_map.get(scol)
                if smat is None or (scol == 5 and not np.isfinite(smat[t, ids]).any()):
                    smat = d.get('volumes') if scol == 5 else None
                if smat is None:
                    smat = d.get('day_pct_stock')
                if smat is None:
                    smat = d.get('strength')
                if smat is not None:
                    vals = smat[t, ids]
                    if scol == 7 and smat is d.get('stock_tier'):
                        vals = np.array([0, 6, 7, 4, 2, 1, 3])[vals.astype(int)]
                    safe_vals = np.where(np.isfinite(vals), vals, -1e9 if sdesc else 1e9)
                    order = np.argsort(-safe_vals if sdesc else safe_vals, kind='stable')
                else:
                    order = np.arange(len(ids))
            if scol < 2 and sdesc:
                order = order[::-1]
            new_ids = ids[order]
        else:
            new_ids = ids
        codes = d.get('codes') or ()
        if self._located_stock_code and self._located_stock_code in codes:
            located = codes.index(self._located_stock_code)
            if located not in new_ids:
                new_ids = np.r_[located, new_ids]

        self._syncing_table_sel = True
        try:
            candidate_ids = []
            if 0 <= k < len(d['sectors']):
                for stock_id in _structural_lead_order(d, t, d['groups'][k], k):
                    stock_id = int(stock_id)
                    tier = int(_metric_value(d, 'stock_tier', t, stock_id, 0))
                    if tier in (1, 2, 3, 6) and _stock_state(d, t, stock_id) not in ('系统保护', '融合否决'):
                        candidate_ids.append(stock_id)
                        if len(candidate_ids) == 3:
                            break
            self.stocks.set_frame(d, t, new_ids, candidate_ids)
            matched_stk = -1
            if self._selected_stock_code and len(new_ids):
                codes_arr = d.get('codes') or ()
                for r_i, sk in enumerate(new_ids.tolist()):
                    if str(codes_arr[int(sk)]) == self._selected_stock_code:
                        matched_stk = int(sk)
                        idx_st = self.stocks.index(r_i, 0)
                        if self._pending_scroll_to_selected:
                            self.stocks_view.selectionModel().setCurrentIndex(
                                idx_st,
                                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                            )
                            self.stocks_view.scrollTo(idx_st, QTableView.ScrollHint.PositionAtCenter)
                            self._pending_scroll_to_selected = False
                        else:
                            self.stocks_view.selectionModel().select(
                                idx_st,
                                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                            )
                            self.stocks_view.selectionModel().setCurrentIndex(
                                idx_st,
                                QItemSelectionModel.SelectionFlag.NoUpdate,
                            )
                        break
            if matched_stk < 0 and self._selected_stock_code:
                self._selected_stock_code = ''
                self._pending_scroll_to_selected = False
        finally:
            self._syncing_table_sel = False
        self._update_tide_favorite_button()
