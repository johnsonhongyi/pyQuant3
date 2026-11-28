# -*- coding: utf-8 -*-
"""全局潮汐：高颜值暗黑 3D 地形热力曲面 / 霓虹波浪双模引擎与高交互板块资金雷达。"""
from __future__ import annotations

import logging
import math
import time
import warnings
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PyQt6.QtCore import (QAbstractTableModel, QByteArray, QItemSelectionModel, QModelIndex, QObject, QPointF, QRect, QRectF,
                          QRunnable, Qt, QThreadPool, QTimer, pyqtSignal)
from PyQt6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QPushButton,
                             QSlider, QSplitter, QTableView, QVBoxLayout, QWidget)

try:
    from pyqtgraph.functions import arrayToQPath as _array_to_qpath
except Exception:
    _array_to_qpath = None

try:
    from ats.ui.styles import load_config_node as _load_cfg_node
    from ats.ui.styles import save_config_nodes as _save_cfg_nodes
    from ats.ui.styles import setup_header_persistence as _setup_hdr_persist
except Exception:
    _load_cfg_node = _save_cfg_nodes = _setup_hdr_persist = None

try:
    from sys_utils import get_app_root, get_conf_path
except Exception:
    get_app_root = get_conf_path = None

from ats.fusion.market_tide import MINUTES, SPLIT, TideSource, minute_label
from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock

log = logging.getLogger(__name__)
TOP_COLORS = ('#ff5e57', '#ff9f43', '#38bdf8', '#2ecc71', '#c084fc')
STOCK_OVERLAY_COLORS = ('#ff4d94', '#a78bfa', '#f59e0b', '#22d3ee', '#34d399', '#fb7185', '#60a5fa')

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


def _kind_mask(data: Optional[dict], filter_mode: str) -> Optional[np.ndarray]:
    if not data or filter_mode == 'all':
        return None
    kinds = data.get('sector_kinds')
    if not kinds:
        return None
    return np.array([k == filter_mode for k in kinds], dtype=bool)


def _metric_matrix(data: dict, metric_mode: str) -> Tuple[np.ndarray, float]:
    def _fallback_base():
        m = data.get('cum_heat')
        if m is not None and np.isfinite(m).any():
            return m, float(data.get('cum_peak') or data.get('day_peak') or 0.8)
        m = data.get('heat')
        return m, float(data.get('day_peak') or 0.8)

    if metric_mode == 'tide_level':
        mat = data.get('tide_level')
        if mat is not None and np.isfinite(mat).any():
            return mat, max(1.5, float(data.get('tide_peak') or 2.0))
        mat = data.get('day_pct')
        if mat is not None and np.isfinite(mat).any():
            return mat, max(1.5, float(data.get('tide_peak') or 2.0))
        m, pk = _fallback_base()
        return m, max(0.8, pk)
    if metric_mode == 'lift':
        mat = data.get('lift')
        if mat is not None and np.isfinite(mat).any():
            return mat, max(1.5, float(data.get('lift_peak') or 1.5))
        m, pk = _fallback_base()
        return m, max(0.8, pk)
    if metric_mode in ('heat_smooth', 'heat'):
        mat = data.get('heat_smooth') if metric_mode == 'heat_smooth' else None
        if mat is None or not np.isfinite(mat).any():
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
    if mat is not None and np.isfinite(mat).any():
        return mat, max(1.5, float(data.get('vwap_peak') or 1.5))
    m, pk = _fallback_base()
    return m, max(0.8, pk)


def _stock_limit_pct(code: str) -> float:
    c = str(code).strip()
    if c.startswith(('300', '301', '688', '689')):
        return 19.2
    if c.startswith(('920', '8', '4')):
        return 29.0
    return 9.3


def _pick_actionable_lead(d: dict, sid: int, slot: int) -> Tuple[str, str, float, float, str]:
    """为板块优选兼具“未封板可操作性 + 开盘即最低/高开高走 + 站稳VWAP水尺 + 流动承接”的跟单核心股。"""
    groups = d.get('groups') or ()
    if not (0 <= sid < len(groups)) or not len(groups[sid]):
        return '', '', float('nan'), float('nan'), '偏高'
    g = groups[sid]
    dps_mat = d.get('day_pct_stock')
    vbs_mat = d.get('vwap_bias_stock')
    str_mat = d.get('strength')
    ol_mat = d.get('open_low_stock')
    pt_vr = d.get('prev_tail_vr')
    px_mat = d.get('prices')
    vol_mat = d.get('volumes')
    amt_mat = d.get('amounts')
    codes = d.get('codes') or ()
    names = d.get('names') or ()

    if dps_mat is None:
        return '', '', float('nan'), float('nan'), '偏高'
    st_dp = dps_mat[slot, g]
    if not np.isfinite(st_dp).any():
        return '', '', float('nan'), float('nan'), '偏高'
    st_vb = vbs_mat[slot, g] if vbs_mat is not None else np.zeros(len(g))
    st_str = str_mat[slot, g] if str_mat is not None else np.zeros(len(g))
    st_px = px_mat[slot, g] if px_mat is not None else np.full(len(g), np.nan)
    st_vol = vol_mat[slot, g] if vol_mat is not None else np.full(len(g), np.nan)
    st_amt = amt_mat[slot, g] if amt_mat is not None else np.full(len(g), np.nan)

    best_follow = (-1e18, -1, '可跟')
    best_high = (-1e18, -1, '偏高')
    best_limit = (-1e18, -1, '封板')

    for j, k_int in enumerate(g.tolist()):
        pct = float(st_dp[j])
        if not np.isfinite(pct):
            continue
        vb = float(st_vb[j]) if np.isfinite(st_vb[j]) else 0.0
        sv = float(st_str[j]) if np.isfinite(st_str[j]) else 0.0
        px = float(st_px[j]) if np.isfinite(st_px[j]) else 0.0
        amt = float(st_amt[j]) if np.isfinite(st_amt[j]) and st_amt[j] > 0 else (
            float(st_vol[j]) * px if np.isfinite(st_vol[j]) and st_vol[j] > 0 and px > 0 else 1e5
        )
        liq_bonus = math.log1p(max(0.0, amt) / 1e5) * 0.6
        ol_flags = int(ol_mat[slot, k_int]) if ol_mat is not None else 0
        is_ol = bool(ol_flags & 1)
        is_gap = bool(ol_flags & 2)
        is_prev_shr = bool(pt_vr is not None and np.isfinite(pt_vr[k_int]) and 0.05 <= float(pt_vr[k_int]) <= 0.85)
        pattern_bonus = (2.4 if is_ol else 0.0) + (1.2 if is_gap else 0.0) + (0.8 if is_prev_shr else 0.0)

        lim = _stock_limit_pct(codes[k_int])
        if pct >= lim:
            sc = pct + liq_bonus * 0.3 + pattern_bonus * 0.5
            if sc > best_limit[0]:
                best_limit = (sc, k_int, '封板')
        elif 1.0 <= pct < (lim - 1.8) and -0.25 <= vb <= 4.8:
            sc = liq_bonus + max(0.0, min(vb, 4.0)) * 0.7 + pct * 0.35 + sv * 0.25 + pattern_bonus
            if sc > best_follow[0]:
                best_follow = (sc, k_int, '可跟')
        else:
            sc = pct * 0.5 + liq_bonus * 0.4 + max(-2.0, min(vb, 4.0)) * 0.3 + pattern_bonus * 0.6
            if sc > best_high[0]:
                best_high = (sc, k_int, '偏高')

    chosen = best_follow if best_follow[1] >= 0 else (best_high if best_high[1] >= 0 else best_limit)
    if chosen[1] < 0:
        return '', '', float('nan'), float('nan'), '偏高'
    bk = chosen[1]
    bpx = float(px_mat[slot, bk]) if px_mat is not None and np.isfinite(px_mat[slot, bk]) else float('nan')
    return str(codes[bk]), str(names[bk]), float(dps_mat[slot, bk]), bpx, chosen[2]


def _sector_jaccard(groups: tuple, s1: int, s2: int) -> float:
    if s1 == s2:
        return 1.0
    g1, g2 = groups[s1], groups[s2]
    if not len(g1) or not len(g2):
        return 0.0
    inter = int(np.isin(g1, g2, assume_unique=False).sum())
    union = len(g1) + len(g2) - inter
    return float(inter / max(1, union))


def compute_v3_catch_items(
    d: Optional[dict],
    slot: int,
    kmask: Optional[np.ndarray] = None,
    pinned_tracks: Optional[Dict[int, dict]] = None,
    pinned_only: bool = False,
) -> List[dict]:
    """扫描截至 slot 的严格因果轨迹（零未来函数）：手动📌追踪优先 + 4D结构强度与四大经典模式自动盯盘。"""
    if not d or slot < 0 or not d.get('sectors'):
        return []
    n_sec = len(d['sectors'])
    vb_mat = d.get('vwap_bias')
    if vb_mat is None or not np.isfinite(vb_mat[slot]).any():
        vb_mat, _ = _metric_matrix(d, 'cum_heat')
    if vb_mat is None:
        return []
    dp_mat = d.get('day_pct')
    if dp_mat is None:
        dp_mat = vb_mat
    lift_mat = d.get('lift')
    vr_mat = d.get('vol_ratio')
    abv_mat = d.get('above_vwap_ratio')
    sus_mat = d.get('sustain')
    br_mat = d.get('breadth')
    am_mat = d.get('above_multi_vwap')
    ol_mat = d.get('open_low_ratio')
    pt_mat = d.get('prev_tail_shrink_ratio')
    ol_stk_mat = d.get('open_low_stock')
    groups = d.get('groups') or ()

    step = max(1, (int(slot) + 47) // 48) if slot > 0 else 1
    curve_ticks = np.unique(np.r_[np.arange(0, int(slot) + 1, step), int(slot)])
    curve_src = d.get('tide_level')
    if curve_src is None or not np.isfinite(curve_src[slot]).any():
        curve_src = vb_mat

    codes = d.get('codes') or ()
    code_to_idx = {str(c): i for i, c in enumerate(codes)}
    px_mat = d.get('prices')
    dps_mat = d.get('day_pct_stock')

    def _build_pin_item(sid: int, trk: dict) -> dict:
        dp_now = float(dp_mat[slot, sid]) if np.isfinite(dp_mat[slot, sid]) else 0.0
        vb_now = float(vb_mat[slot, sid]) if np.isfinite(vb_mat[slot, sid]) else 0.0
        vr_now = float(vr_mat[slot, sid]) if vr_mat is not None and np.isfinite(vr_mat[slot, sid]) else float('nan')
        pin_sec_pct = float(trk.get('pin_sec_pct', dp_now))
        delta_sec = dp_now - pin_sec_pct
        hold_vwap = vb_now >= -0.10
        pin_t_lbl = str(trk.get('pin_time_str') or minute_label(int(trk.get('pin_slot', slot))))

        l_code = str(trk.get('lead_code') or '')
        l_name = str(trk.get('lead_name') or '')
        l_pct = float('nan')
        l_px_now = float('nan')
        op_state = str(trk.get('op_state') or '可跟')
        k_lead = code_to_idx.get(l_code, -1)
        lead_ol = False
        if k_lead >= 0:
            if dps_mat is not None and np.isfinite(dps_mat[slot, k_lead]):
                l_pct = float(dps_mat[slot, k_lead])
            if px_mat is not None and np.isfinite(px_mat[slot, k_lead]):
                l_px_now = float(px_mat[slot, k_lead])
            if ol_stk_mat is not None:
                lead_ol = bool(int(ol_stk_mat[slot, k_lead]) & 1)
            lim = _stock_limit_pct(l_code)
            if np.isfinite(l_pct):
                op_state = '封板' if l_pct >= lim else ('可跟' if l_pct < lim - 1.5 else '偏高')

        pin_l_px = float(trk.get('pin_lead_px', float('nan')))
        if np.isfinite(l_px_now) and np.isfinite(pin_l_px) and pin_l_px > 0.0:
            delta_lead = (l_px_now / pin_l_px - 1.0) * 100.0
            note_s = f"标{pin_t_lbl} 股{delta_lead:+.1f}% {'守✓' if hold_vwap else '破⚠'}"
        else:
            note_s = f"标{pin_t_lbl} 板块{delta_sec:+.1f}% {'守✓' if hold_vwap else '破⚠'}"

        ol_pct = float(ol_mat[slot, sid]) if ol_mat is not None and np.isfinite(ol_mat[slot, sid]) else 0.0
        return dict(
            sid=int(sid),
            sector=str(d['sectors'][sid]),
            kind='PIN',
            badge='📌追踪',
            color='#fbbf24',
            tau=int(trk.get('pin_slot', slot)),
            note=note_s,
            day_pct=dp_now,
            vwap_bias=vb_now,
            vol_ratio=vr_now,
            lead_code=l_code,
            lead_name=l_name,
            lead_pct=l_pct,
            lead_px=l_px_now,
            op_state=op_state,
            lead_open_low=lead_ol,
            struct_score=100.0,
            max_dd=0.0,
            open_low_pct=ol_pct,
            pinned=True,
            pin_slot=int(trk.get('pin_slot', slot)),
            delta_sec_pct=delta_sec,
            curve=curve_src[curve_ticks, sid].astype(np.float64, copy=False),
            vr_curve=vr_mat[curve_ticks, sid].astype(np.float64, copy=False) if vr_mat is not None else None,
            ticks=curve_ticks,
        )

    out: List[dict] = []
    deferred_pins: List[dict] = []
    used_sids = set()
    pin_limit = 5 if pinned_only else 3

    # 1. 手动 📌 标记优先置顶：仅看追踪最多 5 条；混合模式保底前 3 席，剩余留给自动盯盘
    if pinned_tracks:
        for sid, trk in list(pinned_tracks.items()):
            if not (0 <= sid < n_sec):
                continue
            if kmask is not None and len(kmask) == n_sec and not kmask[sid]:
                continue
            pin_item = _build_pin_item(int(sid), trk)
            if len(out) < pin_limit:
                out.append(pin_item)
                used_sids.add(int(sid))
            elif len(out) + len(deferred_pins) < 5:
                deferred_pins.append(pin_item)

    if pinned_only or len(out) >= 5:
        return out

    # 2. 向量化 4D 结构强度评估（只切 0..slot，严格因果）
    cur_valid = np.isfinite(vb_mat[slot]) & np.isfinite(dp_mat[slot])
    if kmask is not None and len(kmask) == n_sec:
        cur_valid &= kmask
    cands = np.flatnonzero(cur_valid)
    cands = np.array([sid for sid in cands.tolist() if sid not in used_sids], dtype=np.int32)
    if not len(cands):
        out.extend(deferred_pins[: 5 - len(out)])
        return out

    t_end = int(slot) + 1
    vb_sub = vb_mat[:t_end, cands].astype(np.float64, copy=False)
    dp_sub = dp_mat[:t_end, cands].astype(np.float64, copy=False)
    abv_sub = abv_mat[:t_end, cands].astype(np.float64, copy=False) if abv_mat is not None else np.full((t_end, len(cands)), 60.0)

    ign = np.isfinite(vb_sub) & (vb_sub > 0.15) & np.isfinite(dp_sub) & (dp_sub > 0.5) & np.isfinite(abv_sub) & (abv_sub >= 55.0)
    has_ign = ign.any(axis=0)
    t_start = np.where(has_ign, np.argmax(ign, axis=0), int(slot))

    row_idx = np.arange(t_end)[:, None]
    post_mask = (row_idx >= t_start[None, :]) & np.isfinite(dp_sub)
    dp_for_cum = np.where(post_mask, dp_sub, -1e9)
    run_max = np.maximum.accumulate(dp_for_cum, axis=0)
    dd_mat = np.where(post_mask, np.maximum(0.0, run_max - dp_sub), 0.0)
    max_dd_arr = dd_mat.max(axis=0)

    post_vb = (row_idx >= t_start[None, :]) & np.isfinite(vb_sub)
    hold_cnt = (post_vb & (vb_sub >= -0.10)).sum(axis=0)
    post_cnt = np.maximum(1, post_vb.sum(axis=0))
    hold_ratio = np.where(has_ign, hold_cnt / post_cnt, 0.0)

    if t_end > 1:
        dp_fill = np.where(np.isfinite(dp_sub), dp_sub, 0.0)
        diffs = np.diff(dp_fill, axis=0)
        step_mask = (np.arange(t_end - 1)[:, None] >= t_start[None, :]) & np.isfinite(dp_sub[1:]) & np.isfinite(dp_sub[:-1])
        neg_steps = np.where(step_mask & (diffs < 0.0), -diffs, 0.0).sum(axis=0)
    else:
        neg_steps = np.zeros(len(cands), dtype=np.float64)

    dp_cur = np.nan_to_num(dp_mat[slot, cands].astype(np.float64, copy=False), nan=0.0)
    vb_cur = np.nan_to_num(vb_mat[slot, cands].astype(np.float64, copy=False), nan=0.0)
    abv_cur = np.nan_to_num(abv_mat[slot, cands].astype(np.float64, copy=False), nan=55.0) if abv_mat is not None else np.full(len(cands), 55.0)
    br_cur = np.nan_to_num(br_mat[slot, cands].astype(np.float64, copy=False), nan=50.0) if br_mat is not None else abv_cur
    am_cur = np.nan_to_num(am_mat[slot, cands].astype(np.float64, copy=False), nan=0.0) if am_mat is not None else np.zeros(len(cands))
    ol_cur = np.nan_to_num(ol_mat[slot, cands].astype(np.float64, copy=False), nan=0.0) if ol_mat is not None else np.zeros(len(cands))
    pt_cur = np.nan_to_num(pt_mat[cands].astype(np.float64, copy=False), nan=0.0) if pt_mat is not None else np.zeros(len(cands))
    vr_cur = vr_mat[slot, cands].astype(np.float64, copy=False) if vr_mat is not None else np.full(len(cands), np.nan)
    lf_cur = np.nan_to_num(lift_mat[slot, cands].astype(np.float64, copy=False), nan=0.0) if lift_mat is not None else np.zeros(len(cands))
    sus_cur = sus_mat[slot, cands].astype(np.float64, copy=False) if sus_mat is not None else np.zeros(len(cands))
    dp5_cur = np.nan_to_num(dp_mat[max(0, int(slot) - 5), cands].astype(np.float64, copy=False), nan=dp_cur)
    d_dp_cur = dp_cur - dp5_cur
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', RuntimeWarning)
        hi_to_t = np.nan_to_num(np.nanmax(dp_sub, axis=0), nan=dp_cur)

    # D1 涨得早 + 早盘守低 (0..28) | D2 带动强 (0..25) | D3 回撤少 (0..25) | D4 拉升果决稳定 (0..22)
    d1 = (
        np.where(has_ign, np.clip((140.0 - t_start) / 135.0, 0.0, 1.0) * 18.0, 0.0)
        + np.clip(ol_cur / 30.0, 0.0, 1.0) * 8.0
        + np.clip(pt_cur / 40.0, 0.0, 1.0) * 2.0
    )
    d2 = (
        np.clip((br_cur - 45.0) / 55.0, 0.0, 1.0) * 11.0
        + np.clip((abv_cur - 45.0) / 55.0, 0.0, 1.0) * 9.0
        + np.clip(am_cur / 100.0, 0.0, 1.0) * 5.0
    )
    d3 = np.where(has_ign | (dp_cur > 0.3), np.clip(1.0 - max_dd_arr / 3.2, 0.0, 1.0) * 19.0 + hold_ratio * 6.0, 0.0)
    d4 = (
        np.clip(sus_cur / 90.0, 0.0, 1.0) * 7.0
        + np.clip(np.maximum(0.0, dp_cur) / np.maximum(0.5, neg_steps) / 2.5, 0.0, 1.0) * 8.0
        + np.clip(vb_cur / 3.5, 0.0, 1.0) * 7.0
    )
    ss_arr = np.where(dp_cur > 0.0, d1 + d2 + d3 + d4, np.clip(vb_cur * 5.0, 0.0, 25.0))

    # 四大建仓/异动候选分类（每板块赋予主特征模式与对应注记）
    cand_by_kind: Dict[str, List[Tuple[float, int, int, str]]] = {'STRUCT': [], 'OPEN_LOW': [], 'SHRINK': [], 'VREV': [], 'EARLY': []}
    meta_by_sid: Dict[int, Tuple[float, float, float]] = {}

    vrev_boost = 1.25 if int(slot) >= SPLIT else 1.0
    for j, sid in enumerate(cands.tolist()):
        ss = float(ss_arr[j])
        dd = float(max_dd_arr[j])
        dp_s = float(dp_cur[j])
        vb_s = float(vb_cur[j])
        abv_s = float(abv_cur[j])
        vr_s = float(vr_cur[j]) if np.isfinite(vr_cur[j]) else float('nan')
        lf_s = float(lf_cur[j])
        ol_s = float(ol_cur[j])
        pt_s = float(pt_cur[j])
        hi_s = float(hi_to_t[j])
        ddp_s = float(d_dp_cur[j])
        t_st = int(t_start[j])
        meta_by_sid[sid] = (ss, dd, ol_s)

        if dp_s > 0.6 and vb_s > 0.15 and ss >= 42.0:
            note = f"强{ss:.0f} 早{minute_label(t_st)} 撤{dd:.1f}%"
            cand_by_kind['STRUCT'].append((ss, sid, t_st, note))

        if dp_s > 0.4 and vb_s >= -0.05 and ol_s >= 10.0:
            sc_ol = ss + ol_s * 0.45
            note = f"守低{ol_s:.0f}% 强{ss:.0f} {dp_s:+.1f}%"
            cand_by_kind['OPEN_LOW'].append((sc_ol, sid, t_st, note))

        is_shr_ratio = np.isfinite(vr_s) and (0.20 <= vr_s <= 0.82)
        if (dp_s >= 0.6 or hi_s >= 1.5) and vb_s >= -0.20 and abv_s >= 50.0 and (is_shr_ratio or pt_s >= 30.0):
            vr_txt = f"缩{vr_s:.2f}x" if is_shr_ratio else f"尾缩{pt_s:.0f}%"
            sc_shr = ss * 0.55 + (max(0.0, 1.0 - (vr_s if is_shr_ratio else 0.70)) * 24.0) + max(0.0, 2.5 - dd) * 4.0
            note = f"{vr_txt} 撤{dd:.1f}% {dp_s:+.1f}%"
            cand_by_kind['SHRINK'].append((sc_shr, sid, int(slot), note))

        if lf_s >= 1.8 and vb_s > 0.15 and abv_s >= 54.0 and ddp_s >= 0.20:
            sc_v = (lf_s * 6.5 + ddp_s * 5.0 + vb_s * 3.5 + ss * 0.35) * vrev_boost
            note = f"V反+{lf_s:.1f}% {dp_s:+.1f}%"
            cand_by_kind['VREV'].append((sc_v, sid, int(slot), note))

        if vb_s > 0.05 or dp_s > 0.2:
            cand_by_kind['EARLY'].append((ss + vb_s * 2.0, sid, int(slot), f"强{ss:.0f} 水尺{vb_s:+.1f}%"))

    picked: List[Tuple[str, int, float, int, str]] = []
    auto_sids: List[int] = []

    def _not_overlapping(cand_sid: int) -> bool:
        if cand_sid in used_sids:
            return False
        if not groups:
            return True
        return all(_sector_jaccard(groups, cand_sid, prev_sid) <= 0.55 for prev_sid in auto_sids)

    # 先保底各精选代表：结构强 -> 早盘守低 -> 缩量回踩 -> 午后V反
    for kind in ('STRUCT', 'OPEN_LOW', 'SHRINK', 'VREV'):
        cand_by_kind[kind].sort(key=lambda it: it[0], reverse=True)
        for sc, sid, tau, note in cand_by_kind[kind]:
            if len(out) + len(picked) >= 5:
                break
            if _not_overlapping(sid):
                picked.append((kind, sid, sc, tau, note))
                used_sids.add(sid)
                auto_sids.append(sid)
                break

    # 再按结构强为主补满 5 条（Jaccard > 0.55 不重复刷屏）
    if len(out) + len(picked) < 5:
        merged = []
        for kind in ('STRUCT', 'OPEN_LOW', 'SHRINK', 'VREV', 'EARLY'):
            for item in cand_by_kind[kind]:
                merged.append((kind, item[1], item[0], item[2], item[3]))
        merged.sort(key=lambda x: x[2], reverse=True)
        for kind, sid, sc, tau, note in merged:
            if len(out) + len(picked) >= 5:
                break
            if _not_overlapping(sid):
                picked.append((kind, sid, sc, tau, note))
                used_sids.add(sid)
                auto_sids.append(sid)

    if len(out) + len(picked) < min(4, len(cands)):
        cur_order = cands[np.argsort(-ss_arr, kind='stable')]
        for check_ov in (True, False):
            for sid in cur_order.tolist():
                if len(out) + len(picked) >= 4:
                    break
                if sid in used_sids or (check_ov and not _not_overlapping(sid)):
                    continue
                v_s = float(vb_mat[slot, sid])
                picked.append(('EARLY', sid, float(meta_by_sid.get(sid, (0.0,))[0]), int(slot), f"水尺{v_s:+.1f}%"))
                used_sids.add(sid)
                auto_sids.append(sid)

    badge_map = {
        'STRUCT': ('🔥结构强', '#ff6b6b'),
        'OPEN_LOW': ('🌅早守低', '#f59e0b'),
        'SHRINK': ('💧缩量回', '#22d3ee'),
        'VREV': ('⚡V反弹', '#38bdf8'),
        'EARLY': ('⚡起势', '#f7b731'),
    }
    for kind, sid, _sc, tau, note in picked:
        badge_txt, badge_col = badge_map[kind]
        dp_now = float(dp_mat[slot, sid]) if np.isfinite(dp_mat[slot, sid]) else 0.0
        vb_now = float(vb_mat[slot, sid]) if np.isfinite(vb_mat[slot, sid]) else 0.0
        vr_now = float(vr_mat[slot, sid]) if vr_mat is not None and np.isfinite(vr_mat[slot, sid]) else float('nan')
        lead_code, lead_name, lead_pct, lead_px, op_state = _pick_actionable_lead(d, sid, slot)
        k_lead_chk = code_to_idx.get(lead_code, -1)
        lead_ol = bool(ol_stk_mat is not None and k_lead_chk >= 0 and (int(ol_stk_mat[slot, k_lead_chk]) & 1))
        ss_v, dd_v, ol_v = meta_by_sid.get(sid, (0.0, 0.0, 0.0))
        out.append(
            dict(
                sid=int(sid),
                sector=str(d['sectors'][sid]),
                kind=kind,
                badge=badge_txt,
                color=badge_col,
                tau=int(tau),
                note=note,
                day_pct=dp_now,
                vwap_bias=vb_now,
                vol_ratio=vr_now,
                lead_code=lead_code,
                lead_name=lead_name,
                lead_pct=lead_pct,
                lead_px=lead_px,
                op_state=op_state,
                lead_open_low=lead_ol,
                struct_score=ss_v,
                max_dd=dd_v,
                open_low_pct=ol_v,
                pinned=False,
                curve=curve_src[curve_ticks, sid].astype(np.float64, copy=False),
                vr_curve=vr_mat[curve_ticks, sid].astype(np.float64, copy=False) if vr_mat is not None else None,
                ticks=curve_ticks,
            )
        )
    if len(out) < 5 and deferred_pins:
        out.extend(deferred_pins[: 5 - len(out)])
    return out


class TideCatchStrip(QWidget):
    """悬浮可拖动/可折叠的 V3 潮汐捕手 + 缩量可观测线 + 高级标记跟踪卡。"""

    sector_clicked = pyqtSignal(int)
    stock_detail_requested = pyqtSignal(str, str)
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
    ):
        sel_changed = self.selected_sid != int(selected_sid)
        self.selected_sid = int(selected_sid)
        p_cnt = len(pinned_tracks) if pinned_tracks else 0
        self.pinned_count = p_cnt
        pin_sig = tuple(sorted(
            (int(k), int(v.get('pin_slot', -1)), str(v.get('lead_code') or ''), str(v.get('op_state') or ''))
            for k, v in (pinned_tracks or {}).items()
        ))
        mask_sig = None if kmask is None else np.asarray(kmask, dtype=np.uint8).tobytes()
        sig = (id(d), d.get('version', 0) if d else -1, int(slot), mask_sig, pin_sig, self.pinned_only, int(selected_sid))
        if sig != self._sig:
            self._sig = sig
            self.items = compute_v3_catch_items(d, int(slot), kmask, pinned_tracks=pinned_tracks, pinned_only=self.pinned_only)
            if not self.pinned_only and d is not None and 0 <= int(selected_sid) < len(d.get('sectors') or ()):
                selected_sid = int(selected_sid)
                pinned = [it for it in self.items if it.get('pinned')]
                automatic = [it for it in self.items if not it.get('pinned')]
                chosen = next((it for it in automatic if int(it.get('sid', -1)) == selected_sid), None)
                if chosen is None:
                    chosen = self._build_selected_item(d, int(slot), selected_sid)
                if chosen is not None:
                    automatic = [it for it in automatic if int(it.get('sid', -1)) != selected_sid]
                    self.items = (pinned + [chosen] + automatic)[:5]
            self.update()
        elif sel_changed:
            self.update()

    @staticmethod
    def _build_selected_item(d: dict, slot: int, sid: int) -> Optional[dict]:
        """为表格选中项提供即时焦点行；候选强度和排序仍由现有捕手算法负责。"""
        sectors = d.get('sectors') or ()
        if not (0 <= sid < len(sectors)):
            return None
        vb_mat = d.get('vwap_bias')
        if vb_mat is None or not np.isfinite(vb_mat[slot]).any():
            vb_mat, _ = _metric_matrix(d, 'cum_heat')
        if vb_mat is None:
            return None
        dp_mat = d.get('day_pct')
        if dp_mat is None:
            dp_mat = vb_mat
        vb = float(vb_mat[slot, sid]) if np.isfinite(vb_mat[slot, sid]) else float('nan')
        dp = float(dp_mat[slot, sid]) if np.isfinite(dp_mat[slot, sid]) else float('nan')
        vr_mat = d.get('vol_ratio')
        vr = float(vr_mat[slot, sid]) if vr_mat is not None and np.isfinite(vr_mat[slot, sid]) else float('nan')
        sus_mat = d.get('sustain')
        sus = int(sus_mat[slot, sid]) if sus_mat is not None else 0
        curve_src = d.get('tide_level')
        if curve_src is None or not np.isfinite(curve_src[slot]).any():
            curve_src = vb_mat
        step = max(1, (int(slot) + 47) // 48) if slot > 0 else 1
        ticks = np.unique(np.r_[np.arange(0, int(slot) + 1, step), int(slot)])
        lead_code, lead_name, lead_pct, lead_px, op_state = _pick_actionable_lead(d, sid, slot)
        codes = d.get('codes') or ()
        lead_idx = next((i for i, code in enumerate(codes) if str(code) == lead_code), -1)
        ol_mat = d.get('open_low_stock')
        lead_open_low = bool(ol_mat is not None and lead_idx >= 0 and (int(ol_mat[slot, lead_idx]) & 1))
        note_parts = [f'选{minute_label(slot)}']
        if np.isfinite(vb):
            note_parts.append(f'尺{vb:+.1f}')
        if np.isfinite(vr):
            note_parts.append(f'量{vr:.2f}x')
        note_parts.append(f'持{sus}m')
        return dict(
            sid=sid, sector=str(sectors[sid]), kind='SELECTED', badge='🎯已选', color='#38bdf8',
            tau=int(slot), note=' '.join(note_parts), day_pct=dp, vwap_bias=vb, vol_ratio=vr,
            lead_code=lead_code, lead_name=lead_name, lead_pct=lead_pct, lead_px=lead_px,
            op_state=op_state, lead_open_low=lead_open_low, struct_score=float('nan'),
            max_dd=float('nan'), open_low_pct=float('nan'), pinned=False,
            curve=curve_src[ticks, sid].astype(np.float64, copy=False),
            vr_curve=vr_mat[ticks, sid].astype(np.float64, copy=False) if vr_mat is not None else None,
            ticks=ticks,
        )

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
                self.stock_detail_requested.emit(it['lead_code'], it['lead_name'])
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
        pm_key = (w, h, self._sig, self.selected_sid, self._hover_row, self._hover_pin, self._hover_lead, self._collapsed, self.pinned_only, self.pinned_count)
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
        p.drawText(8, 17, '✥ V3 潮汐捕手 · 手动📌优先 + 自动盯盘(点📌/点龙头)')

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
            if not self.items:
                p.setPen(QColor('#64748b'))
                msg = '暂无📌标记跟踪项，点击板块右侧📌即可加入回放跟踪' if self.pinned_only else '等待满足 VWAP 水平尺的捕捉信号…'
                p.drawText(self.rect().adjusted(8, 24, -8, -4), Qt.AlignmentFlag.AlignCenter, msg)
            else:
                self._paint_rows(p, w, h)

        p.end()
        self._pm_key = pm_key
        self._pm_cache = pm
        qp = QPainter(self)
        qp.drawPixmap(0, 0, pm)
        qp.end()

    def _paint_rows(self, p: QPainter, w: int, h: int):
        y0 = 27.0
        row_h = (h - y0 - 4.0) / 5.0
        split_x = min(max(180.0, w * 0.61), max(180.0, w - 30.0))

        f_row = p.font()
        f_row.setPointSize(8)
        f_row.setBold(False)
        p.setFont(f_row)
        fm = p.fontMetrics()

        for i, it in enumerate(self.items[:5]):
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

            # 可操作龙头胶囊（🌅守低可跟 / 🟢可跟 / 🟡偏高 / 🔴封板，点击直达个股详情）
            lead_rect: Optional[QRectF] = None
            lead_right = split_x - 4.0
            if it['lead_code']:
                op = it.get('op_state', '可跟')
                dot = '🌅' if (op == '可跟' and it.get('lead_open_low')) else ('🟢' if op == '可跟' else ('🔴' if op == '封板' else '🟡'))
                lp_s = f"{it['lead_pct']:+.1f}%" if np.isfinite(it['lead_pct']) else ''
                lead_txt = f"{dot}{it['lead_name']} {lp_s}".strip()
                ltw = min(116.0, float(fm.horizontalAdvance(lead_txt)) + 10.0)
                lead_rect = QRectF(lead_right - ltw, rect.top() + 3.0, ltw, rect.height() - 6.0)
                is_lhov = i == self._hover_lead
                l_bd = '#22c55e' if op == '可跟' else ('#ef4444' if op == '封板' else '#eab308')
                p.setPen(QPen(QColor('#fbbf24' if is_lhov else l_bd), 0.9))
                p.setBrush(QColor('#1e3d52' if is_lhov else '#112536'))
                p.drawRoundedRect(lead_rect, 3, 3)
                p.setPen(QColor('#bbf7d0' if op == '可跟' else ('#fca5a5' if op == '封板' else '#fde68a')))
                p.drawText(lead_rect.adjusted(3, 0, -3, 0), Qt.AlignmentFlag.AlignCenter, fm.elidedText(lead_txt, Qt.TextElideMode.ElideRight, int(ltw - 4)))
                lead_right = lead_rect.left() - 4.0
            self._lead_rects.append(lead_rect)

            # 板块名 + 跟踪/信号注记
            note_txt = str(it['note'])
            ntw = min(112.0, float(fm.horizontalAdvance(note_txt)) + 4.0)
            name_x = b_rect.right() + 5.0
            name_max_w = max(42.0, lead_right - name_x - ntw - 2.0)
            p.setPen(QColor('#f1f5f9'))
            p.drawText(QRectF(name_x, rect.top(), name_max_w, rect.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, fm.elidedText(it['sector'], Qt.TextElideMode.ElideRight, int(name_max_w)))
            p.setPen(b_col)
            p.drawText(QRectF(lead_right - ntw, rect.top(), ntw, rect.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, note_txt)

            # 右半区：缩量/放量柱 + 0%=VWAP水尺虚线 + 走势折线 + 标记竖线
            gx0 = split_x + 4.0
            gx1 = rect.right() - 5.0
            gy0 = rect.top() + 3.0
            gy1 = rect.bottom() - 3.0
            gw = max(20.0, gx1 - gx0)
            gh = max(10.0, gy1 - gy0)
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


class TidePlot(QWidget):
    picked = pyqtSignal(int)
    lod_finished = pyqtSignal()
    camera_changed = pyqtSignal(float, float, float)
    clear_stock_overlay_requested = pyqtSignal()
    stock_overlay_removed = pyqtSignal(int)
    reset_catch_pos_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(360, 260)
        self.setMouseTracking(True)
        self.data: Optional[dict] = None
        self.angle, self.tilt, self.zoom = -0.68, 0.56, 1.08
        self.vertical_pan = 0.0
        self.slot, self.selected = 0, -1
        self.selected_stock: int = -1
        self.selected_stocks: List[int] = []
        self.highlighted_sector_ids: List[int] = []
        self.filter_mode = 'all'
        self.metric_mode = 'vwap_bias'
        self.render_style = 'surface'  # 'surface' | 'wave'
        self.origin = None
        self.dragged = False
        self._interacting = False
        self._hover_info: Optional[Tuple[float, float, int]] = None
        self.pinned_tracks: Dict[int, dict] = {}
        self._callout_rects: List[QRectF] = []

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

    def show_frame(
        self,
        data,
        slot: int,
        selected: int,
        filter_mode: str = 'all',
        metric_mode: str = 'vwap_bias',
        render_style: str = 'surface',
    ):
        data_changed = data is not self.data or (
            data is not None and self.data is not None and data.get('version') != self.data.get('version')
        )
        key_changed = (
            data_changed
            or self.slot != int(slot)
            or self.filter_mode != (filter_mode or 'all')
            or self.metric_mode != (metric_mode or 'vwap_bias')
        )
        style_changed = self.render_style != (render_style or 'surface')
        self.data = data
        self.slot = int(slot)
        self.selected = int(selected)
        self.filter_mode = filter_mode or 'all'
        self.metric_mode = metric_mode or 'vwap_bias'
        self.render_style = render_style or 'surface'
        if data_changed:
            self._slice_key = None
            self._slice_cache = None
        if key_changed or style_changed:
            self._mesh_cache = None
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

    def set_selected_stocks(self, stock_indices):
        values = []
        for raw in (() if stock_indices is None else stock_indices):
            try:
                stock_idx = int(raw)
            except (TypeError, ValueError):
                continue
            if stock_idx >= 0 and stock_idx not in values:
                values.append(stock_idx)
        if values != self.selected_stocks:
            self.selected_stocks = values
            self.selected_stock = values[0] if values else -1
            self.update()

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
            self.update()

    def set_camera(self, angle: float, tilt: float, zoom: float, vertical_pan: Optional[float] = None):
        self.angle = float(angle)
        self.tilt = max(-0.95, min(0.95, float(tilt)))
        self.zoom = max(0.65, min(1.85, float(zoom)))
        if vertical_pan is not None:
            self.vertical_pan = max(-0.32, min(0.32, float(vertical_pan)))
        self._mesh_cache = None
        self._bg_pixmap = None
        self.update()
        self.update()

    def resizeEvent(self, event):
        self._mesh_cache = None
        self._bg_pixmap = None
        self._bg_pixmap_key = None
        super().resizeEvent(event)
        for ch in self.children():
            if hasattr(ch, 'adapt_to_parent'):
                ch.adapt_to_parent()
            elif hasattr(ch, 'clamp_to_parent'):
                ch.clamp_to_parent()

    def _get_slice(self):
        d = self.data
        end = max(0, int(self.slot))
        lod = bool(self._interacting)
        key = (id(d), d.get('version', 0), end, self.filter_mode, self.metric_mode, lod)
        if self._slice_key == key and self._slice_cache is not None:
            return self._slice_cache

        mat, peak = _metric_matrix(d, self.metric_mode)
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

        # 按板块原始分类+名称稳定分桶（不再每分钟跳换代表股），每桶沿时间计算平稳聚合曲面，呈现连续海平面演进
        ordered = cand
        max_t = 16 if lod else 28
        step_t = max(1, (end + max_t - 1) // max_t) if end > 0 else 1
        ticks = np.unique(
            np.r_[
                np.arange(0, end + 1, step_t),
                [x for x in (SPLIT - 1, SPLIT, end) if x <= end],
            ]
        ).astype(int)

        lane_cap = (16 if lod else 26) if self.render_style == 'surface' else (20 if lod else 34)
        sizes = d.get('sizes')
        if len(ordered) > lane_cap:
            buckets = np.array_split(ordered, lane_cap)
            lane_sids_list = []
            z_rows = []
            sub_mat = mat[ticks]
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', RuntimeWarning)
                for b in buckets:
                    # 稳定锚定代表板块：优先选桶内成员规模最大或居中的板块，避免每分钟跳变
                    if sizes is not None and len(sizes) > int(b[-1]):
                        rep_sid = int(b[int(np.argmax(sizes[b]))])
                    else:
                        rep_sid = int(b[len(b) // 2])
                    lane_sids_list.append(rep_sid)
                    z_rows.append(np.nanmean(sub_mat[:, b], axis=1))
            lane_sids = np.array(lane_sids_list, dtype=np.int32)
            z = np.vstack(z_rows)
        else:
            lane_sids = ordered
            z = mat[np.ix_(ticks, lane_sids)].T  # shape: (n_lanes, n_ticks)

        valid = np.isfinite(z)
        z_raw = np.nan_to_num(z, nan=0.0)
        # 掩码感知平滑：缺失值不当作 0，也不跨午休真实跳空抹平地形。
        z_safe = z_raw.copy()
        gap_thr = max(2.2, peak * 0.65)
        lunch_jumps = np.zeros((len(lane_sids), max(0, len(ticks) - 1)), dtype=bool)
        lunch_edges = np.flatnonzero((ticks[:-1] < SPLIT) & (ticks[1:] >= SPLIT))
        for c in lunch_edges.tolist():
            pair_valid = valid[:, c] & valid[:, c + 1]
            lunch_jumps[:, c] = pair_valid & (np.abs(z[:, c + 1] - z[:, c]) > gap_thr)
        if z_safe.shape[0] >= 3 and z_safe.shape[1] >= 3:
            for _ in range(2):
                prior = z_safe.copy()
                left_ok = valid[:-2] & valid[1:-1]
                right_ok = valid[2:] & valid[1:-1]
                weights = 0.22 * left_ok + 0.56 * valid[1:-1] + 0.22 * right_ok
                smooth = (
                    0.22 * left_ok * prior[:-2]
                    + 0.56 * valid[1:-1] * prior[1:-1]
                    + 0.22 * right_ok * prior[2:]
                )
                z_safe[1:-1] = np.where(valid[1:-1], smooth / np.maximum(weights, 1e-9), 0.0)
                prior = z_safe.copy()
                left_ok = valid[:, :-2] & valid[:, 1:-1] & ~lunch_jumps[:, :-1]
                right_ok = valid[:, 2:] & valid[:, 1:-1] & ~lunch_jumps[:, 1:]
                weights = 0.20 * left_ok + 0.60 * valid[:, 1:-1] + 0.20 * right_ok
                smooth = (
                    0.20 * left_ok * prior[:, :-2]
                    + 0.60 * valid[:, 1:-1] * prior[:, 1:-1]
                    + 0.20 * right_ok * prior[:, 2:]
                )
                z_safe[:, 1:-1] = np.where(valid[:, 1:-1], smooth / np.maximum(weights, 1e-9), 0.0)

        top5 = ranked(cur_vals, kmask, top_n=5).tolist()
        # 寻找最深低洼与最快增速标牌点
        finite_cand = cand[np.isfinite(cur_vals[cand])]
        trough_id = int(finite_cand[int(np.argmin(cur_vals[finite_cand]))]) if len(finite_cand) else -1
        accel_mat = d.get('accel')
        fast_id = -1
        if accel_mat is not None and len(finite_cand):
            av = accel_mat[end, finite_cand]
            if np.isfinite(av).any():
                fast_id = int(finite_cand[int(np.nanargmax(av))])

        self._slice_key = key
        self._slice_cache = (ticks, lane_sids, z, z_safe, valid, peak, top5, trough_id, fast_id, n_vis)
        return self._slice_cache

    @staticmethod
    def _connect_edges(
        ticks: np.ndarray,
        vals: np.ndarray,
        valid_cols: Optional[np.ndarray] = None,
        gap_thr: float = 2.5,
    ) -> np.ndarray:
        """判断相邻时间点是否连线：午休前后默认连续连接，仅当真实大幅跳空时才断开。"""
        if len(ticks) < 2:
            return np.array([], dtype=bool)
        conn = np.ones(len(ticks) - 1, dtype=bool)
        cross = np.flatnonzero((ticks[:-1] < SPLIT) & (ticks[1:] >= SPLIT))
        for c in cross.tolist():
            if valid_cols is not None and not (valid_cols[c] and valid_cols[c + 1]):
                continue
            v0, v1 = vals[c], vals[c + 1]
            if np.isfinite(v0) and np.isfinite(v1) and abs(float(v1) - float(v0)) > gap_thr:
                conn[c] = False
        return conn

    @staticmethod
    def _lunch_jump_edges(ticks: np.ndarray, vals: np.ndarray, valid: np.ndarray, gap_thr: float) -> np.ndarray:
        jumps = np.zeros((vals.shape[0], max(0, len(ticks) - 1)), dtype=bool)
        cross = np.flatnonzero((ticks[:-1] < SPLIT) & (ticks[1:] >= SPLIT))
        for c in cross.tolist():
            ok = valid[:, c] & valid[:, c + 1]
            jumps[:, c] = ok & np.isfinite(vals[:, c]) & np.isfinite(vals[:, c + 1]) & (
                np.abs(vals[:, c + 1] - vals[:, c]) > gap_thr
            )
        return jumps

    def _project_fn(self, w: int, h: int, peak: float):
        a, b = math.cos(self.angle), math.sin(self.angle)
        denom = abs(a) + abs(b) * 0.65
        z_scale = self.zoom
        tilt = self.tilt

        def project(t_norm, l_norm, val):
            x = t_norm - 0.5
            y = l_norm - 0.5
            px = w * (0.49 + 0.80 * z_scale * (a * x - b * y * 0.72) / denom)
            py = h * (0.57 + self.vertical_pan + 0.48 * z_scale * tilt * (b * x + a * y * 0.72) - 0.21 * z_scale * val / peak)
            depth = b * x + a * y * 0.72
            return px, py, depth

        return project

    def _geometry(self):
        """构建 3D 地形投影网格与多边形深度排序（同时兼容点击命中测试）。"""
        d = self.data
        w, h = max(1, self.width()), max(1, self.height())
        ticks, lane_sids, z, z_safe, valid, peak, top5, trough_id, fast_id, n_vis = self._get_slice()

        mesh_key = (self._slice_key, w, h, round(self.angle, 4), round(self.tilt, 4), round(self.zoom, 3), round(self.vertical_pan, 4), self.render_style)
        if self._mesh_key == mesh_key and self._mesh_cache is not None:
            return self._mesh_cache

        project = self._project_fn(w, h, peak)
        n_lanes, n_ticks = z.shape
        t_norms = ticks.astype(np.float32) / float(max(1, len(MINUTES) - 1))
        l_norms = np.linspace(0.0, 1.0, max(1, n_lanes), dtype=np.float32)

        xx, yy, dd = project(t_norms[None, :], l_norms[:, None], z_safe)
        xx = np.broadcast_to(xx, z.shape)
        yy = np.broadcast_to(yy, z.shape)
        dd = np.broadcast_to(dd, z.shape)

        # 底面投影坐标 (z = -peak)，LOD 交互期间跳过以减少 50% 投影与多边形开销
        lod = bool(self._interacting)
        if self.render_style == 'surface' and not lod:
            bx, by, _ = project(t_norms[None, :], l_norms[:, None], np.full_like(z_safe, -peak))
            bx = np.broadcast_to(bx, z.shape)
            by = np.broadcast_to(by, z.shape)
        else:
            bx = by = None

        quad_meta = None
        if self.render_style == 'surface' and n_lanes > 1 and n_ticks > 1:
            # 向量化构建全部面片深度索引并由远到近排序 (Painter's Algorithm)
            q_depth = 0.25 * (dd[:-1, :-1] + dd[1:, :-1] + dd[1:, 1:] + dd[:-1, 1:])
            q_val = 0.25 * (z_safe[:-1, :-1] + z_safe[1:, :-1] + z_safe[1:, 1:] + z_safe[:-1, 1:])
            q_ok = valid[:-1, :-1] & valid[1:, :-1] & valid[1:, 1:] & valid[:-1, 1:]
            lunch_jumps = self._lunch_jump_edges(ticks, z, valid, gap_thr=max(2.2, peak * 0.65))
            for c in np.flatnonzero((ticks[:-1] < SPLIT) & (ticks[1:] >= SPLIT)).tolist():
                q_ok[:, c] &= ~(lunch_jumps[:-1, c] | lunch_jumps[1:, c])
            rows, cols = np.nonzero(q_ok)
            if len(rows):
                order = np.argsort(q_depth[rows, cols], kind='stable')
                rows = rows[order]
                cols = cols[order]
                nv = np.clip((q_val[rows, cols] + peak) / (2.0 * peak), 0.0, 1.0)
                q_cidx = np.clip(np.rint(nv * 255.0), 0, 255).astype(np.int32)
                quad_meta = (rows, cols, q_cidx, bx, by)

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
        )
        return self._mesh_cache

    def _ensure_bg_pixmap(self, w: int, h: int, geom) -> QPixmap:
        bg_key = (w, h, self._mesh_key)
        if self._bg_pixmap is not None and self._bg_pixmap_key == bg_key:
            return self._bg_pixmap

        xx, yy, z, z_safe, valid, ticks, lane_sids, project, peak, quad_meta, lane_order, _top5, _tr, _fa, _nv = geom
        pm = QPixmap(w, h)
        pm.fill(QColor('#071018'))
        bp = QPainter(pm)
        lod = bool(self._interacting)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing, not lod)

        def pt3(t_norm, l_norm, zval):
            px, py, _ = project(t_norm, l_norm, zval)
            return QPointF(float(px), float(py))

        # 1. 底部立体坐标基盘与刻度网格 (Z = -peak)
        bp.setPen(QPen(QColor('#1c3347'), 1))
        for t in (0, 60, 120, 121, 181, 241):
            tn = t / float(len(MINUTES) - 1)
            bp.drawLine(pt3(tn, 0.0, -peak), pt3(tn, 1.0, -peak))
        for ln in np.linspace(0.0, 1.0, 6):
            bp.drawLine(pt3(0.0, ln, -peak), pt3(1.0, ln, -peak))
        # Z 轴标尺立柱与海平面/VWAP水尺(Z=0.0)参考框
        bp.setPen(QPen(QColor('#2c5270'), 1.2))
        bp.drawLine(pt3(0.0, 0.0, -peak), pt3(0.0, 0.0, peak))
        bp.setPen(QPen(QColor(56, 189, 248, 130), 1.0, Qt.PenStyle.DashLine))
        p00, p10, p11, p01 = pt3(0.0, 0.0, 0.0), pt3(1.0, 0.0, 0.0), pt3(1.0, 1.0, 0.0), pt3(0.0, 1.0, 0.0)
        bp.setBrush(QColor(14, 116, 144, 24))
        bp.drawPolygon(QPolygonF((p00, p10, p11, p01)))
        bp.setBrush(Qt.BrushStyle.NoBrush)

        # 2. 渲染主地形
        n_lanes, n_ticks = xx.shape
        if self.render_style == 'surface' and quad_meta is not None:
            rows, cols, q_cidx, bx, by = quad_meta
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
                    bp.setBrush(base_brushes[cidxs[i]])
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
                bp.setBrush(surf_brushes[cidxs[i]])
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
        else:
            # 模式 B：霓虹波浪线框（柔和深海遮挡底衬 + QPainterPath 批量荧光脊线）
            xx_list = xx.tolist()
            yy_list = yy.tolist()
            val_list = valid.tolist()
            n_ls = max(1, len(lane_sids) - 1)
            t0_n = float(ticks[0]) / 241.0 if n_ticks else 0.0
            t1_n = float(ticks[-1]) / 241.0 if n_ticks else 1.0
            base_brush = QBrush(QColor(7, 18, 28, 130))
            for r in lane_order.tolist():
                xr = xx_list[r]
                yr = yy_list[r]
                vr = val_list[r]
                same_half = self._connect_edges(ticks, z[r], valid[r], gap_thr=max(2.2, peak * 0.65))
                if n_ticks > 1:
                    poly_pts = [QPointF(xr[c], yr[c]) for c in range(n_ticks)]
                    _, by_end, _ = project(t1_n, float(r) / n_ls, -peak)
                    _, by_beg, _ = project(t0_n, float(r) / n_ls, -peak)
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

        # 3. 坐标刻度标注
        bp.setPen(QColor('#8bb4cc'))
        f_axis = bp.font()
        f_axis.setPointSize(8)
        bp.setFont(f_axis)
        for t, lbl in ((0, '09:30'), (60, '10:30'), (120, '午休'), (181, '14:00'), (241, '15:00')):
            q = pt3(t / float(len(MINUTES) - 1), 1.0, -peak)
            bp.drawText(q + QPointF(-15, 16), lbl)
        for zv, lbl in ((peak, f'+{peak:.1f}'), (0.0, '0.0'), (-peak, f'-{peak:.1f}')):
            q = pt3(0.0, 0.0, zv)
            bp.drawText(q + QPointF(-36, 4), lbl)

        bp.end()
        self._bg_pixmap_key = bg_key
        self._bg_pixmap = pm
        return pm

    def _draw_callout(self, p: QPainter, x: float, y: float, text: str, border_color: str, fill_alpha: int = 210):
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
        edge = QPointF(min(max(x, rx), rx + tw), min(max(y, ry), ry + th))
        p.setPen(QPen(QColor(border_color), 1.2))
        p.drawLine(QPointF(x, y), edge)
        p.setBrush(QColor(10, 22, 34, fill_alpha))
        p.drawRoundedRect(placed, 4, 4)
        p.setPen(QColor('#f1f5f9'))
        label = metrics.elidedText(str(text), Qt.TextElideMode.ElideRight, max(20, int(tw - 14)))
        p.drawText(placed.adjusted(7, 0, -7, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)

    def _stock_overlay_series(self, stock_idx: int, ticks: np.ndarray):
        if self.data is None:
            return None
        if self.metric_mode == 'vwap_bias':
            stock_mat = self.data.get('vwap_bias_stock')
            series = stock_mat[ticks, stock_idx] if stock_mat is not None else None
            if series is None or not np.isfinite(series).any():
                stock_mat = self.data.get('day_pct_stock')
                series = stock_mat[ticks, stock_idx] if stock_mat is not None else None
        elif self.metric_mode == 'tide_level':
            stock_mat = self.data.get('day_pct_stock')
            series = stock_mat[ticks, stock_idx] if stock_mat is not None else None
        elif self.metric_mode == 'lift':
            stock_mat = self.data.get('day_pct_stock')
            if stock_mat is None:
                return None
            dp_col = stock_mat[:self.slot + 1, stock_idx]
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', RuntimeWarning)
                run_min = np.minimum.accumulate(np.where(np.isfinite(dp_col), dp_col, np.inf))
            series = np.where(
                np.isfinite(dp_col[ticks]) & np.isfinite(run_min[ticks]),
                np.maximum(0.0, dp_col[ticks] - run_min[ticks]),
                np.nan,
            )
        elif self.metric_mode in ('heat_smooth', 'heat'):
            stock_mat = self.data.get('strength')
            series = stock_mat[ticks, stock_idx] if stock_mat is not None else None
        else:
            stock_mat = self.data.get('cum_strength')
            series = stock_mat[ticks, stock_idx] if stock_mat is not None else None
            if series is None or not np.isfinite(series).any():
                stock_mat = self.data.get('day_pct_stock')
                series = stock_mat[ticks, stock_idx] if stock_mat is not None else None
        return series

    def paintEvent(self, event):
        t_start = time.perf_counter()
        p = QPainter(self)
        if self.data is None:
            p.fillRect(self.rect(), QColor('#071018'))
            p.setPen(QColor('#7da5be'))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '正在加载全局潮汐地形截面…')
            return

        w, h = max(1, self.width()), max(1, self.height())
        self._callout_rects = [
            QRectF(child.geometry())
            for child in self.children()
            if isinstance(child, QWidget) and child.isVisible() and child.width() > 0 and child.height() > 0
        ]
        geom = self._geometry()
        xx, yy, z, z_safe, valid, ticks, lane_sids, project, peak, _quads, _lo, top5, trough_id, fast_id, n_vis = geom
        bg_pm = self._ensure_bg_pixmap(w, h, geom)
        p.drawPixmap(0, 0, bg_pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # 1. 自动高亮潮汐捕手当前捕获的强势板块；右侧手动选择只控制明细表。
        mat, _ = _metric_matrix(self.data, self.metric_mode)
        sel_ln = 0.5
        sx = sy = sval = None
        highlighted = [sid for sid in self.highlighted_sector_ids if 0 <= sid < len(self.data['sectors'])]
        lane_pos_by_sid = {}
        if len(lane_sids):
            kind_mask = _kind_mask(self.data, self.filter_mode)
            history_valid = np.isfinite(mat[:self.slot + 1]).any(axis=0)
            if kind_mask is not None:
                history_valid &= kind_mask
            ordered_sids = np.flatnonzero(history_valid)
            if not len(ordered_sids):
                ordered_sids = np.flatnonzero(kind_mask) if kind_mask is not None else np.arange(len(self.data['sectors']))
            if len(ordered_sids) <= len(lane_sids):
                lane_pos_by_sid = {int(sid): i for i, sid in enumerate(ordered_sids)}
            else:
                for lane_i, bucket in enumerate(np.array_split(ordered_sids, len(lane_sids))):
                    lane_pos_by_sid.update((int(sid), lane_i) for sid in bucket.tolist())
        lane_values = mat[self.slot, lane_sids] if len(lane_sids) else np.array([], dtype=np.float32)
        time_norms = ticks.astype(np.float32) / float(len(MINUTES) - 1)
        for highlight_i, sid in enumerate(highlighted):
            sel_z = mat[ticks, sid]
            path_valid = np.isfinite(sel_z)
            if not path_valid.any():
                continue
            sel_safe = np.nan_to_num(sel_z, nan=0.0).astype(np.float64)
            if len(sel_safe) >= 3 and self.metric_mode not in ('vwap_bias', 'tide_level', 'heat_smooth'):
                tmp_s = sel_safe.copy()
                sel_safe[1:-1] = 0.25 * tmp_s[:-2] + 0.50 * tmp_s[1:-1] + 0.25 * tmp_s[2:]

            lane_idx = lane_pos_by_sid.get(int(sid))
            if lane_idx is None and len(lane_sids):
                ref_value = float(mat[self.slot, sid]) if np.isfinite(mat[self.slot, sid]) else float('nan')
                if not np.isfinite(ref_value):
                    hist_valid = np.flatnonzero(np.isfinite(mat[:self.slot + 1, sid]))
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
            color = TOP_COLORS[highlight_i % len(TOP_COLORS)]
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
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(color), 2.3))
            p.drawPath(sector_path)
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
            time_note = '' if end_i == len(ticks) - 1 else f' {minute_label(int(ticks[end_i]))}'
            label = f'🔥 {self.data["sectors"][sid]} {current_val:+.2f}{time_note}'
            self._draw_callout(p, float(hx[end_i]), float(hy[end_i]) - 4.0, label, color)
            if sx is None:
                sel_ln = lane_norm
                sx, sy, sval = hx, hy, path_valid

        # 1.5 多只个股走势叠加（沿用原有因果指标、午休断线和板块同车道对比）
        codes_arr = self.data.get('codes') or ()
        if len(ticks) > 1:
            for st_k in self.selected_stocks:
                if not (0 <= st_k < len(codes_arr)):
                    continue
                stk_z = self._stock_overlay_series(st_k, ticks)
                if stk_z is None or not np.isfinite(stk_z).any():
                    continue
                overlay_color = STOCK_OVERLAY_COLORS[st_k % len(STOCK_OVERLAY_COLORS)]
                kval = np.isfinite(stk_z)
                stk_disp = np.clip(np.nan_to_num(stk_z, nan=0.0).astype(np.float64), -peak * 1.45, peak * 1.45)
                same_half = self._connect_edges(ticks, stk_disp, kval, gap_thr=max(2.5, peak * 0.75))
                if len(stk_disp) >= 3:
                    tmp_k = stk_disp.copy()
                    for c in range(1, len(stk_disp) - 1):
                        if kval[c - 1] and kval[c] and kval[c + 1] and same_half[c - 1] and same_half[c]:
                            stk_disp[c] = 0.25 * tmp_k[c - 1] + 0.50 * tmp_k[c] + 0.25 * tmp_k[c + 1]
                kx, ky, _ = project(ticks.astype(np.float32) / float(len(MINUTES) - 1), sel_ln, stk_disp)
                stk_path = QPainterPath()
                in_k = False
                for c in range(len(ticks)):
                    if not kval[c] or (c > 0 and not same_half[c - 1]):
                        in_k = False
                    if kval[c]:
                        if not in_k:
                            stk_path.moveTo(float(kx[c]), float(ky[c]))
                            in_k = True
                        else:
                            stk_path.lineTo(float(kx[c]), float(ky[c]))
                # 个股与板块同车道落差竖线（仅抽取约 8 个采样点展示剪刀差）
                if sx is not None and sy is not None and sval is not None:
                    connector_color = QColor(overlay_color)
                    connector_color.setAlpha(95)
                    p.setPen(QPen(connector_color, 0.9, Qt.PenStyle.DotLine))
                    step_d = max(1, len(ticks) // 8)
                    for c in range(0, len(ticks), step_d):
                        if kval[c] and sval[c]:
                            p.drawLine(QPointF(float(sx[c]), float(sy[c])), QPointF(float(kx[c]), float(ky[c])))

                p.setBrush(Qt.BrushStyle.NoBrush)
                glow_color = QColor(overlay_color)
                glow_color.setAlpha(85)
                p.setPen(QPen(glow_color, 5.0))
                p.drawPath(stk_path)
                p.setPen(QPen(QColor(overlay_color), 2.3))
                p.drawPath(stk_path)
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
                    names_arr = self.data.get('names') or ()
                    nm_s = str(names_arr[st_k]) if st_k < len(names_arr) else str(codes_arr[st_k])
                    dp_txt = f"{dp_v:+.1f}%" if np.isfinite(dp_v) else "—"
                    vb_txt = f" 尺{vb_v:+.1f}%" if np.isfinite(vb_v) else ""
                    self._draw_callout(p, float(kx[k_end]), float(ky[k_end]) - 4.0, f"⚡{codes_arr[st_k]} {nm_s} {dp_txt}{vb_txt}", overlay_color, fill_alpha=230)

        # 2. 绘制关键山峰(Top2) / 增速峰 / 低洼谷地 悬浮标牌
        if len(lane_sids) and len(ticks):
            sid_to_lane = {int(sid): i for i, sid in enumerate(lane_sids)}
            markers: List[Tuple[int, str, str]] = []
            if len(top5) >= 1 and int(top5[0]) in sid_to_lane:
                s0 = int(top5[0])
                markers.append((s0, f"🔥 {self.data['sectors'][s0]} {mat[self.slot, s0]:+.2f}", '#ff5e57'))
            if fast_id >= 0 and fast_id != (int(top5[0]) if len(top5) else -1) and fast_id in sid_to_lane:
                acc = self.data.get('accel')
                av = float(acc[self.slot, fast_id]) if acc is not None else 0.0
                markers.append((fast_id, f"⚡ {self.data['sectors'][fast_id]} Δ{av:+.2f}", '#f7b731'))
            if trough_id >= 0 and trough_id in sid_to_lane:
                markers.append((trough_id, f"🌊 低洼:{self.data['sectors'][trough_id]} {mat[self.slot, trough_id]:+.2f}", '#38bdf8'))
            for sid, lbl, col in markers:
                if sid in highlighted:
                    continue
                r = sid_to_lane[sid]
                if valid[r, -1]:
                    self._draw_callout(p, float(xx[r, -1]), float(yy[r, -1]), lbl, col)

        # 2.5 高级回放标记锚点（显示用户在 3D 地形上 📌 钉住的时间点与标后涨跌幅）
        if self.pinned_tracks and len(lane_sids) and len(ticks):
            dp_m = self.data.get('day_pct')
            end_vals_m = np.nan_to_num(mat[self.slot, lane_sids], nan=0.0)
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
                    cur_vp = mat[self.slot, p_sid]
                    cur_lp = float(cur_vp) if np.isfinite(cur_vp) else 0.0
                    ln_p = float(np.searchsorted(end_vals_m, cur_lp)) / max(1, len(lane_sids) - 1)
                z_pin = float(mat[pin_slot, p_sid]) if np.isfinite(mat[pin_slot, p_sid]) else 0.0
                t_norm_p = float(pin_slot) / float(max(1, len(MINUTES) - 1))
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
                pin_lbl = f"📌{trk.get('pin_time_str', '')} {self.data['sectors'][p_sid][:6]} {delta_p:+.1f}%"
                self._draw_callout(p, float(px_m), float(py_m) - 6.0, pin_lbl, '#f59e0b', fill_alpha=225)

        # 3. 鼠标悬停即时浮窗提示
        if self._hover_info is not None:
            hx, hy, h_sid = self._hover_info
            if 0 <= h_sid < len(self.data['sectors']):
                val = float(mat[self.slot, h_sid]) if np.isfinite(mat[self.slot, h_sid]) else 0.0
                lf = float(self.data['lift'][self.slot, h_sid]) if self.data.get('lift') is not None and np.isfinite(self.data['lift'][self.slot, h_sid]) else 0.0
                vr = float(self.data['vol_ratio'][self.slot, h_sid]) if self.data.get('vol_ratio') is not None and np.isfinite(self.data['vol_ratio'][self.slot, h_sid]) else float('nan')
                br = float(self.data['breadth'][self.slot, h_sid]) if np.isfinite(self.data['breadth'][self.slot, h_sid]) else 0.0
                sus = int(self.data['sustain'][self.slot, h_sid]) if self.data.get('sustain') is not None else 0
                vr_s = f' · 量比 {vr:.2f}x' if np.isfinite(vr) else ''
                tip = f"{self.data['sectors'][h_sid]} | 值 {val:+.2f} | 弹升 +{lf:.1f}% | 持续 {sus}m{vr_s} | 涨家 {br:.0f}%"
                self._draw_callout(p, hx, hy, tip, '#38bdf8', fill_alpha=235)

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
            'vwap_bias': 'VWAP水平尺 (%)',
            'tide_level': '当日潮汐 (海平面%)',
            'lift': '低洼弹升 (谷底拉升%)',
            'heat_smooth': '5m 爆发动能 (平滑)',
            'cum_heat': '当日累计超额 (pp)',
            'heat': '5m 爆发动能 (pp)',
            'flow': '量价资金流向',
        }.get(self.metric_mode, '板块强度')
        up_r = self.data.get('market_up_ratio')
        mkt_up = float(up_r[self.slot]) if up_r is not None and np.isfinite(up_r[self.slot]) else float('nan')
        up_txt = f' · 全市场涨家 {mkt_up:.0f}%' if np.isfinite(mkt_up) else ''
        hud_line1 = f'{metric_cn} | 有效板块 {n_vis} | 时刻 {minute_label(self.slot)}{up_txt}'
        if highlighted:
            capture_names = []
            for sid in highlighted[:4]:
                value = float(mat[self.slot, sid]) if np.isfinite(mat[self.slot, sid]) else float('nan')
                value_txt = f' {value:+.1f}' if np.isfinite(value) else ''
                capture_names.append(f"{self.data['sectors'][sid]}{value_txt}")
            capture_txt = '自动捕获: ' + '、'.join(capture_names)
            if len(highlighted) > 4:
                capture_txt += '…'
        else:
            capture_txt = '自动捕获: 等待潮汐捕手发现强势板块'
        overlay_codes = [str(self.data['codes'][k]) for k in self.selected_stocks if 0 <= k < len(self.data.get('codes') or ())]
        if overlay_codes:
            capture_txt += f" · 个股叠加({len(overlay_codes)}):{','.join(overlay_codes[:3])}"
            if len(overlay_codes) > 3:
                capture_txt += '…'
        hud_line2 = f"{capture_txt} · 渲染 {self._last_draw_ms:.1f}ms · {'热力地形' if self.render_style=='surface' else '霓虹波浪'}"

        fm = p.fontMetrics()
        hud_w = min(max(120, w - 78), max(fm.horizontalAdvance(hud_line1), fm.horizontalAdvance(hud_line2)) + 24)
        hud_y = max(8, h - 50)
        p.setPen(QPen(QColor('#1e3a52'), 1))
        p.setBrush(QColor(8, 18, 28, 210))
        p.drawRoundedRect(8, hud_y, int(hud_w), 42, 5, 5)
        max_txt_w = max(80, int(hud_w) - 16)
        p.setPen(QColor('#e2f1fa'))
        p.drawText(16, hud_y + 17, fm.elidedText(hud_line1, Qt.TextElideMode.ElideRight, max_txt_w))
        p.setPen(QColor('#7dd3fc'))
        p.drawText(16, hud_y + 35, fm.elidedText(hud_line2, Qt.TextElideMode.ElideRight, max_txt_w))

    def _hit_lane(self, px: float, py: float) -> Tuple[int, float]:
        if self._mesh_cache is None:
            return -1, 1e9
        xx, yy, _z, _zs, valid, _tk, lane_sids, *_ = self._mesh_cache
        if not len(lane_sids) or xx.shape[1] == 0:
            return -1, 1e9
        dx = xx - px
        dy = yy - py
        dist2 = np.where(valid, dx * dx + dy * dy, np.inf)
        if not np.isfinite(dist2).any():
            return -1, 1e9
        r, c = np.unravel_index(int(np.argmin(dist2)), dist2.shape)
        min_d2 = float(dist2[r, c])
        if min_d2 <= 625.0:  # 25px 容差，方便直接点中山峰与低洼面片
            return int(lane_sids[r]), min_d2
        return -1, min_d2

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.origin = event.position()
            self.dragged = False

    def mouseMoveEvent(self, event):
        if self.origin is None:
            if self._mesh_cache is not None and not self._interacting:
                sid, d2 = self._hit_lane(float(event.position().x()), float(event.position().y()))
                new_hover = (float(event.position().x()), float(event.position().y()), sid) if (sid >= 0 and d2 <= 256.0) else None
                if new_hover != self._hover_info:
                    self._hover_info = new_hover
                    self.update()
            return
        delta = event.position() - self.origin
        if not self.dragged and delta.manhattanLength() < 4:
            return
        self.dragged = True
        self._hover_info = None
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
        if self._hover_info is not None:
            self._hover_info = None
            self.update()
        super().leaveEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta != 0:
            factor = 1.08 if delta > 0 else 0.92
            self.zoom = max(0.65, min(1.85, self.zoom * factor))
            self._mesh_cache = None
            self.update()
            self.camera_changed.emit(self.angle, self.tilt, self.zoom)
            event.accept()

    def mouseReleaseEvent(self, event):
        if self.origin is not None:
            if self.dragged:
                self._lod_timer.start()
                self.camera_changed.emit(self.angle, self.tilt, self.zoom)
            elif self._mesh_cache is not None:
                hit_sid, _ = self._hit_lane(float(event.position().x()), float(event.position().y()))
                if hit_sid >= 0:
                    self.picked.emit(hit_sid)
        self.origin = None

    def reset_camera(self):
        self.angle, self.tilt, self.zoom = -0.68, 0.56, 1.08
        self.vertical_pan = 0.0
        self._interacting = False
        self._mesh_cache = None
        self._bg_pixmap = None
        self.update()
        self.camera_changed.emit(self.angle, self.tilt, self.zoom)

    def mouseDoubleClickEvent(self, event):
        self.reset_camera()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        act_reset = menu.addAction('复位 3D 视角与缩放 (Reset)')
        act_catch = menu.addAction('重置捕手悬浮窗位置')
        remove_actions = {}
        if self.selected_stocks:
            remove_menu = menu.addMenu(f'移除单条叠加 ({len(self.selected_stocks)})')
            codes = self.data.get('codes') or () if self.data is not None else ()
            names = self.data.get('names') or () if self.data is not None else ()
            for stock_idx in self.selected_stocks:
                code = str(codes[stock_idx]) if 0 <= stock_idx < len(codes) else str(stock_idx)
                name = str(names[stock_idx]) if 0 <= stock_idx < len(names) else ''
                action = remove_menu.addAction(f'{code} {name}'.strip())
                remove_actions[action] = stock_idx
        act_clr_stk = menu.addAction(f'清空全部叠加个股走势 ({len(self.selected_stocks)})')
        act_clr_stk.setEnabled(bool(self.selected_stocks))
        chosen = menu.exec(event.globalPos())
        if chosen == act_reset:
            self.reset_camera()
        elif chosen == act_catch:
            self.reset_catch_pos_requested.emit()
        elif chosen == act_clr_stk:
            self.set_selected_stock(-1)
            self.clear_stock_overlay_requested.emit()
        elif chosen in remove_actions:
            stock_idx = remove_actions[chosen]
            self.remove_selected_stock(stock_idx)
            self.stock_overlay_removed.emit(stock_idx)


class TideSectorModel(QAbstractTableModel):
    """全量板块雷达表：Top 5 置顶高亮展示，并支持查看 VWAP水尺、谷底弹升、缩量与低洼板块。"""

    HEADERS = ('#', '板块', '水尺%', '当日%', '弹升%', '持续m', '量比x', '涨家%')

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data_frame: Optional[dict] = None
        self.slot = 0
        self.rows: List[Tuple[int, int]] = []  # (sector_id, global_rank_1_based)
        self.metric_mode = 'vwap_bias'

    def set_frame(self, frame: Optional[dict], slot: int, rows: List[Tuple[int, int]], metric_mode: str = 'vwap_bias'):
        self.beginResetModel()
        self.data_frame = frame
        self.slot = int(slot)
        self.rows = rows
        self.metric_mode = metric_mode or 'vwap_bias'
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
        if role == Qt.ItemDataRole.ForegroundRole:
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
                val_m, _ = _metric_matrix(d, self.metric_mode)
            elif col == 3:
                val_m = d.get('day_pct')
            elif col == 4:
                val_m = d.get('lift')
            if val_m is not None:
                v = float(val_m[t, sid])
                if np.isfinite(v):
                    return _CLR_POS if v > 0 else (_CLR_NEG if v < 0 else _CLR_NEU)
            return None

        if col == 0:
            return f'★{global_rk}' if 1 <= global_rk <= 5 else str(global_rk)
        if col == 1:
            return d['sectors'][sid]
        if col == 2:
            mat, _ = _metric_matrix(d, self.metric_mode)
            v = float(mat[t, sid]) if mat is not None else float('nan')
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
        return None


class TideStockModel(QAbstractTableModel):
    """板块成分股明细表：展示现价、当日涨幅、VWAP水尺偏离%、量额。"""

    HEADERS = ('代码', '名称', '现价', '当日%', '水尺%', '量额')

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data_frame: Optional[dict] = None
        self.slot = 0
        self.ids = np.array([], dtype=int)

    def set_frame(self, frame: Optional[dict], slot: int, ids):
        self.beginResetModel()
        self.data_frame = frame
        self.slot = int(slot)
        self.ids = ids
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
        ):
            return None
        if not index.isValid() or self.data_frame is None:
            return None
        k = int(self.ids[index.row()])
        col = index.column()
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter) if col < 2 else int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        d, t = self.data_frame, self.slot
        if role == Qt.ItemDataRole.ForegroundRole:
            m = d.get('day_pct_stock') if col in (2, 3) else ((d.get('vwap_bias_stock') if d.get('vwap_bias_stock') is not None else d.get('strength')) if col == 4 else None)
            if m is not None:
                v = float(m[t, k])
                if np.isfinite(v):
                    return _CLR_POS if v > 0 else (_CLR_NEG if v < 0 else _CLR_NEU)
            return None

        if col == 0:
            return d['codes'][k]
        if col == 1:
            return d['names'][k]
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
            if m is None or not np.isfinite(m[t, k]):
                m = d.get('strength')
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


class MarketTideDialog(QDialog):
    def __init__(
        self,
        parent=None,
        source: Optional[TideSource] = None,
        df_provider: Optional[Callable[[], Any]] = None,
        link_stock_cb: Optional[Callable[[str, str], Any]] = None,
        detail_stock_cb: Optional[Callable[[str, str], Any]] = None,
        config_storage_path: Optional[str] = None,
    ):
        super().__init__(None)
        self._host_ref = parent
        self._df_provider = df_provider
        self._link_stock_cb = link_stock_cb
        self._detail_stock_cb = detail_stock_cb
        if config_storage_path:
            self._config_storage_path = str(config_storage_path)
        elif get_conf_path is not None and get_app_root is not None:
            self._config_storage_path = str(get_conf_path('market_tide_ui.json', get_app_root()))
        else:
            self._config_storage_path = None
        self._closing = False
        self._layout_restored = False
        self.anchor_edge = None
        self.normal_geometry: Optional[QRect] = None
        self.is_hidden_state = False
        self.stays_on_top = False
        self._in_snap_action = False
        self._has_hovered_since_show = False
        self.leave_ticks = 0
        self.pinned_tracks: Dict[int, dict] = {}

        self.setWindowTitle('全局资金潮汐 · VWAP水平尺 3D 地形与板块轮动雷达')
        self.resize(1360, 800)
        self.setStyleSheet(_DARK_QSS)

        self.source = source or TideSource()
        self.result = _Result()
        self.result.ready.connect(self._received)
        self.busy = False
        self.frame: Optional[dict] = None
        self.epoch = 0
        self.active_request = 0

        # 排序与快捷视图状态
        self._sector_preset = 'all'  # 'all' | 'hot' | 'lift' | 'shrink' | 'trough' | ''
        self._sector_sort_col = 2
        self._sector_sort_desc = True
        self._stock_sort_col = 3
        self._stock_sort_desc = True
        self._last_table_sync_ts = 0.0
        self._last_sector_sig = None
        self._last_stock_sig = None
        self._selected_stock_code: str = ''
        self._overlay_stock_codes: List[str] = []
        self._syncing_table_sel: bool = False

        # 顶部控制条（完整展示日期不截断）
        self.day = QComboBox()
        self.day.setMinimumWidth(118)
        self.day.addItem('最新交易日', '')

        self.metric_box = QComboBox()
        self.metric_box.addItem('VWAP水平尺', 'vwap_bias')
        self.metric_box.addItem('当日潮汐%', 'tide_level')
        self.metric_box.addItem('低洼弹升%', 'lift')
        self.metric_box.addItem('5m 动能', 'heat_smooth')

        self.style_box = QComboBox()
        self.style_box.addItem('热力地形', 'surface')
        self.style_box.addItem('霓虹波浪', 'wave')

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
        self.clock.setMinimumWidth(52)
        f_clk = QFont('Consolas', 12, QFont.Weight.Bold)
        self.clock.setFont(f_clk)
        self.clock.setStyleSheet('color: #38bdf8; padding: 0 4px;')

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)

        self.plot = TidePlot()
        # 悬浮可拖动/可折叠的 V3 潮汐捕手挂在 3D 画布之上，释放 100% 地形视野高度
        self.catch_strip = TideCatchStrip(self.plot)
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
            ('all', 'Top5置顶'),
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
        self.search_edit.textChanged.connect(self._draw)
        preset_bar.addWidget(self.search_edit)
        self.auto_col_btn = QPushButton('自动列')
        self.auto_col_btn.setMaximumWidth(58)
        self.auto_col_btn.clicked.connect(lambda: self._auto_fit_tables(save=True))
        preset_bar.addWidget(self.auto_col_btn)
        right.addLayout(preset_bar)

        self._sector_default_widths = [34, 114, 54, 56, 56, 46, 52, 50]
        self._stock_default_widths = [58, 72, 56, 62, 58, 70]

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
        self.stocks_view.setToolTip('单击联动；双击叠加到 3D；右键查看 ATS 自选监控相关操作')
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
        self.stocks_view.clicked.connect(self._on_stock_clicked)
        self.stocks_view.doubleClicked.connect(self._on_stock_double_clicked)
        self.stocks_view.customContextMenuRequested.connect(self._show_stock_context_menu)
        self.stocks_view.selectionModel().currentRowChanged.connect(self._on_stock_current_changed)
        self.plot.picked.connect(self._select_sector_by_id)
        self.plot.camera_changed.connect(lambda *_a: self._schedule_save_layout())
        self.plot.clear_stock_overlay_requested.connect(self._on_clear_stock_overlay)
        self.plot.stock_overlay_removed.connect(self._on_stock_overlay_removed)
        self.plot.reset_catch_pos_requested.connect(self._on_reset_catch_pos)
        self.catch_strip.sector_clicked.connect(self._select_sector_by_id)
        self.catch_strip.stock_detail_requested.connect(self._emit_detail_stock)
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
        for widget in (self.day, self.metric_box, self.style_box, self.kind_filter, self.follow, self.play, self.slider, self.clock):
            bar.addWidget(widget)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(6)
        layout.addLayout(bar)
        layout.addWidget(split, 1)
        layout.addWidget(self.status)

        self.timer = QTimer(self)
        self.timer.setInterval(3000)
        self.timer.timeout.connect(self.refresh)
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
        self.snap_timer.timeout.connect(self._magnetic_dock.detect_and_snap)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._magnetic_dock.check_hover)

        self.day.currentIndexChanged.connect(self._day_changed)
        self.metric_box.currentIndexChanged.connect(self._draw)
        self.metric_box.currentIndexChanged.connect(lambda *_a: self._schedule_save_layout())
        self.style_box.currentIndexChanged.connect(self._draw)
        self.style_box.currentIndexChanged.connect(lambda *_a: self._schedule_save_layout())
        self.kind_filter.currentIndexChanged.connect(self._kind_filter_changed)
        self.kind_filter.currentIndexChanged.connect(lambda *_a: self._schedule_save_layout())
        self.follow.toggled.connect(self._follow)
        self.play.toggled.connect(self._play)
        self.slider.sliderPressed.connect(self.plot.begin_lod_interaction)
        self.slider.valueChanged.connect(self._draw)
        self.slider.actionTriggered.connect(self._on_slider_action)
        self.plot.lod_finished.connect(self._draw)
        self.sector.currentIndexChanged.connect(self._draw)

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
            self._sector_sort_col, self._sector_sort_desc = 2, True
        self._draw()

    def _on_sector_header_clicked(self, col: int):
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
        self._draw()

    def _on_stock_header_clicked(self, col: int):
        if self._stock_sort_col == col:
            self._stock_sort_desc = not self._stock_sort_desc
        else:
            self._stock_sort_col = col
            self._stock_sort_desc = col >= 2
        self._draw()

    def _on_sector_row_clicked(self, index: QModelIndex):
        if not index.isValid() or not (0 <= index.row() < len(self.top.rows)):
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

    def _emit_link_stock(self, code: str, name: str):
        cb = self._link_stock_cb
        if cb is None and self._host_ref is not None and hasattr(self._host_ref, 'link_stock'):
            cb = self._host_ref.link_stock
        if cb is not None:
            try:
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

    def _on_stock_clicked(self, index: QModelIndex):
        if not index.isValid() or self.frame is None or not (0 <= index.row() < len(self.stocks.ids)):
            return
        k = int(self.stocks.ids[index.row()])
        code = str(self.frame['codes'][k])
        name = str(self.frame['names'][k])
        self._selected_stock_code = code
        self._emit_link_stock(code, name)

    def _on_stock_current_changed(self, current: QModelIndex, _prev: QModelIndex):
        if self._syncing_table_sel:
            return
        self._on_stock_clicked(current)

    def _on_clear_stock_overlay(self):
        self._selected_stock_code = ''
        self._overlay_stock_codes.clear()
        self.plot.set_selected_stocks(())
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

    def _on_stock_double_clicked(self, index: QModelIndex):
        if not index.isValid() or self.frame is None or not (0 <= index.row() < len(self.stocks.ids)):
            return
        k = int(self.stocks.ids[index.row()])
        code = str(self.frame['codes'][k])
        self._selected_stock_code = code
        if code not in self._overlay_stock_codes:
            self._overlay_stock_codes.append(code)
        self._sync_plot_overlays(self.frame)
        self.status.setText(f'已叠加 {code} · 当前 3D 个股线 {len(self._overlay_stock_codes)} 条；右键行可打开详情及 ATS 操作')

    def _sync_plot_overlays(self, frame: Optional[dict] = None):
        frame = frame or self.frame
        if frame is None:
            self.plot.set_selected_stocks(())
            return
        code_to_idx = {str(code): i for i, code in enumerate(frame.get('codes') or ())}
        stock_ids = [code_to_idx[code] for code in self._overlay_stock_codes if code in code_to_idx]
        self.plot.set_selected_stocks(stock_ids)

    def _on_stock_overlay_removed(self, stock_idx: int):
        if self.frame is None or not (0 <= int(stock_idx) < len(self.frame.get('codes') or ())):
            return
        removed_code = str(self.frame['codes'][int(stock_idx)])
        self._overlay_stock_codes = [code for code in self._overlay_stock_codes if code != removed_code]
        self._sync_plot_overlays(self.frame)

    def _stock_context_row(self, index: QModelIndex):
        if not index.isValid() or self.frame is None or not (0 <= index.row() < len(self.stocks.ids)):
            return None
        stock_idx = int(self.stocks.ids[index.row()])
        codes = self.frame.get('codes') or ()
        names = self.frame.get('names') or ()
        if not (0 <= stock_idx < len(codes)):
            return None
        code = str(codes[stock_idx])
        name = str(names[stock_idx]) if stock_idx < len(names) else code
        return stock_idx, code, name

    def _show_stock_context_menu(self, pos):
        index = self.stocks_view.indexAt(pos)
        target = self._stock_context_row(index)
        if target is None:
            return
        stock_idx, code, name = target
        host = self._host_ref
        sector_value = self.sector.currentData()
        sector_idx = int(sector_value) if sector_value is not None else -1
        sector_name = str(self.frame['sectors'][sector_idx]) if 0 <= sector_idx < len(self.frame['sectors']) else ''

        menu = QMenu(self.stocks_view)
        menu.setObjectName('marketTideStockMenu')
        menu.setToolTipsVisible(True)
        overlay_action = menu.addAction(('移除' if code in self._overlay_stock_codes else '叠加') + f' {code} 的 3D 走势')
        if self._overlay_stock_codes:
            menu.addAction(f'清除全部 3D 个股叠加 ({len(self._overlay_stock_codes)})', self._on_clear_stock_overlay)
        menu.addSeparator()
        menu.addAction(f'📋 复制股票代码 {name} ({code})', lambda _checked=False, c=code: self._copy_stock_code(c))
        menu.addAction('🔍 诊断所选个股', lambda _checked=False, c=code: self._diagnose_watchlist_stock(c))
        menu.addSeparator()
        menu.addAction(f'⚡ 发送到异动联动 {code}', lambda _checked=False, c=code, n=name: self._emit_link_stock(c, n))
        open_sbc = getattr(host, 'open_sbc_for_stock', None)
        if callable(open_sbc):
            menu.addAction(f'📈 打开 {name} ({code}) SBC 通道走势图', lambda _checked=False, c=code, n=name, cb=open_sbc: cb(c, n))
        menu.addAction(f'🔍 查看 {name} ({code}) 个股详情', lambda _checked=False, c=code, n=name: self._emit_detail_stock(c, n))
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
        if sector_name and callable(getattr(host, 'on_sector_clicked', None)):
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
            chosen = menu.exec(self.stocks_view.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()
        if chosen == overlay_action:
            if code in self._overlay_stock_codes:
                self._overlay_stock_codes = [value for value in self._overlay_stock_codes if value != code]
            else:
                self._overlay_stock_codes.append(code)
            self._sync_plot_overlays(self.frame)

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
        if self.frame is None or not len(self.stocks.ids):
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
                op_state=str(item.get('op_state') or '可跟'),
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
            # 若用户在右下角选中了某只成分股，优先用用户选中的股作为跟踪标的，否则用智能可跟股
            idx = self.stocks_view.currentIndex()
            l_code = l_name = ''
            l_px = float('nan')
            op_state = '可跟'
            if idx.isValid() and 0 <= idx.row() < len(self.stocks.ids):
                sk = int(self.stocks.ids[idx.row()])
                l_code = str(self.frame['codes'][sk])
                l_name = str(self.frame['names'][sk])
                px_m = self.frame.get('prices')
                dp_sm = self.frame.get('day_pct_stock')
                l_px = float(px_m[t, sk]) if px_m is not None and np.isfinite(px_m[t, sk]) else float('nan')
                pct_s = float(dp_sm[t, sk]) if dp_sm is not None and np.isfinite(dp_sm[t, sk]) else 0.0
                lim = _stock_limit_pct(l_code)
                op_state = '封板' if pct_s >= lim else ('可跟' if pct_s < lim - 1.5 else '偏高')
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
        self.catch_strip.set_frame(self.frame, t, k, _kind_mask(self.frame, mode), pinned_tracks=self.pinned_tracks)

    def _auto_fit_tables(self, save: bool = True):
        """按当前面板视口宽度自动均分各列权重，消除截断与横向滚动条并持久化。"""
        vw_top = max(460, self.top_view.viewport().width() - 4)
        top_weights = (0.068, 0.252, 0.115, 0.125, 0.125, 0.100, 0.115, 0.100)
        top_mins = (30, 100, 48, 52, 52, 42, 48, 44)
        for col, (wt, mw) in enumerate(zip(top_weights, top_mins)):
            self.top_view.setColumnWidth(col, max(mw, int(vw_top * wt)))

        vw_stk = max(400, self.stocks_view.viewport().width() - 4)
        stk_weights = (0.145, 0.195, 0.155, 0.175, 0.165, 0.165)
        stk_mins = (54, 66, 52, 56, 54, 58)
        for col, (wt, mw) in enumerate(zip(stk_weights, stk_mins)):
            self.stocks_view.setColumnWidth(col, max(mw, int(vw_stk * wt)))

        if save:
            for tbl in (self.top_view, self.stocks_view):
                fn = getattr(tbl, 'save_header_state', None)
                if callable(fn):
                    fn(sync=True)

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
        chosen = menu.exec(table_view.horizontalHeader().mapToGlobal(pos))
        if chosen == act_auto:
            self._auto_fit_tables(save=True)
        elif chosen == act_reset:
            self._reset_default_widths()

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
            rect = self.normal_geometry if self.normal_geometry is not None else (
                self.normalGeometry() if self.isMaximized() or self.isMinimized() else self.geometry()
            )
            payload = {
                'splitter_hex': self.split.saveState().toHex().data().decode('utf-8'),
                'catch_pos': [int(self.catch_strip.x()), int(self.catch_strip.y())],
                'catch_collapsed': bool(self.catch_strip._collapsed),
                'plot_angle': round(float(self.plot.angle), 4),
                'plot_tilt': round(float(self.plot.tilt), 4),
                'plot_zoom': round(float(self.plot.zoom), 4),
                'plot_vertical_pan': round(float(self.plot.vertical_pan), 4),
                'metric_mode': str(self.metric_box.currentData() or 'vwap_bias'),
                'render_style': str(self.style_box.currentData() or 'surface'),
                'kind_filter': str(self.kind_filter.currentData() or 'all'),
                'win_size': [int(rect.width()), int(rect.height())],
                'window_rect': [int(rect.x()), int(rect.y()), int(rect.width()), int(rect.height())],
                'anchor_edge': self._magnetic_dock.get_anchor_edge(),
                'is_hidden_state': bool(self.is_hidden_state),
                'is_maximized': bool(self.isMaximized()),
            }
            _save_cfg_nodes({'market_tide_ui_layout_v1': payload}, config_path=self._config_storage_path)
        except Exception as exc:
            log.debug('保存潮汐UI布局失败: %s', exc)

    def _restore_ui_layout(self):
        if self._layout_restored:
            return
        self._layout_restored = True
        if _load_cfg_node is None:
            return
        try:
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
                for box, key in ((self.metric_box, 'metric_mode'), (self.style_box, 'render_style'), (self.kind_filter, 'kind_filter')):
                    val = cfg.get(key)
                    if val is not None:
                        b_idx = box.findData(val)
                        if b_idx >= 0:
                            box.blockSignals(True)
                            box.setCurrentIndex(b_idx)
                            box.blockSignals(False)
                c_col = bool(cfg.get('catch_collapsed', False))
                self.catch_strip.set_collapsed(c_col, emit_sig=False)
                c_pos = cfg.get('catch_pos')
                if isinstance(c_pos, (list, tuple)) and len(c_pos) == 2:
                    self.catch_strip.move(int(c_pos[0]), int(c_pos[1]))
                self.catch_strip.clamp_to_parent()
            # 若首次运行尚无历史列宽记录，自动贴合当前视口一次
            saved_hdr = _load_cfg_node('market_tide_sector_header_v1', None, config_path=self._config_storage_path)
            if not saved_hdr:
                QTimer.singleShot(40, lambda: self._auto_fit_tables(save=False))
        except Exception as exc:
            log.debug('恢复潮汐UI布局失败: %s', exc)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.catch_strip.clamp_to_parent()
        if self.anchor_edge and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen()
                                     or self._in_snap_action):
            self.normal_geometry = self.geometry()
        if self._layout_restored:
            self._schedule_save_layout()

    def moveEvent(self, event):
        super().moveEvent(event)
        if not hasattr(self, 'snap_timer'):
            return
        if self.is_hidden_state or self.isMaximized() or self.isFullScreen() or self._in_snap_action:
            self.snap_timer.stop()
        elif self.isVisible():
            self.snap_timer.start(300)

    def keyPressEvent(self, event):
        if self._magnetic_dock.handle_key_press(event):
            return
        super().keyPressEvent(event)

    def _on_magnetic_status(self, message: str):
        if hasattr(self, 'status'):
            self.status.setText(str(message))

    def showEvent(self, event):
        self._closing = False
        super().showEvent(event)
        self._restore_ui_layout()
        if self.isVisible() and not self.is_hidden_state:
            self.timer.start()
            if self.anchor_edge and not self.hover_timer.isActive():
                self.hover_timer.start()
            self.refresh()

    def hideEvent(self, event):
        self.timer.stop()
        self.snap_timer.stop()
        self.hover_timer.stop()
        self.play.setChecked(False)
        super().hideEvent(event)

    def closeEvent(self, event):
        self._closing = True
        self.timer.stop()
        self.animation.stop()
        self.plot._lod_timer.stop()
        self.snap_timer.stop()
        self.hover_timer.stop()
        self.play.setChecked(False)
        self._save_ui_layout()
        for tbl in (self.top_view, self.stocks_view):
            fn = getattr(tbl, 'save_header_state', None)
            if callable(fn):
                try:
                    fn(sync=True)
                except Exception:
                    pass
        self.frame = None
        try:
            self.source.release_memory()
        except Exception:
            pass
        self._magnetic_dock.on_window_closed()
        super().closeEvent(event)

    def _day_changed(self):
        self.epoch += 1
        self.frame = None
        self._last_sector_sig = None
        self._last_stock_sig = None
        self._selected_stock_code = ''
        self._overlay_stock_codes.clear()
        self.pinned_tracks.clear()
        self.plot.set_pinned_tracks(self.pinned_tracks)
        self.plot.set_selected_stocks(())
        self.plot.set_highlighted_sectors(())
        self.catch_strip.set_frame(None, 0, -1, pinned_tracks=self.pinned_tracks)
        self.plot.show_frame(None, 0, -1)
        self.top.set_frame(None, 0, [])
        self.stocks.set_frame(None, 0, np.array([], dtype=int))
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
            mat, _ = _metric_matrix(d, self.metric_box.currentData() or 'vwap_bias')
            last = ranked(mat[max(0, d['latest'])], kmask, top_n=5)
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
            cols = [
                c
                for c in (
                    'ticktime', 'trade', 'close', 'price', 'open', 'low', 'high',
                    'volume', 'vol', 'amount', 'trade_date', 'last_close', 'lastp1d', 'llastp', 'pre_close',
                )
                if c in raw_df.columns
            ]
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
        mv = int(d['market_valid'][self.slider.value()]) if d.get('market_valid') is not None else 0
        self.status.setText(
            f"{d['day']} · {mode} · 分钟缓存{' + ATS 实时' if d['live'] else ''} · "
            f"最近报价 {time.strftime('%H:%M:%S', time.localtime(quote))} · "
            f"有效全市场 {mv} 股 · 名册 {d['roster']} · 拖拽旋转/上下调俯仰 · Shift+上下移图 · "
            f"滚轮缩放/窗口拖至屏幕边缘磁吸 · F整理/Q显隐 · 右键Reset/上下键切股并叠加3D走势"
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

    def _build_sector_rows(self, d: dict, t: int, mode: str, metric_mode: str) -> List[Tuple[int, int]]:
        mat, _ = _metric_matrix(d, metric_mode)
        kmask = _kind_mask(d, mode)
        vals = mat[t]
        if kmask is not None:
            valid_ids = np.flatnonzero(np.isfinite(vals) & kmask)
        else:
            valid_ids = np.flatnonzero(np.isfinite(vals))
        if not len(valid_ids):
            return []

        # 全局按当前维度向量化计算基准名次 (1-based)，确保 Top 5 徽标稳定一致
        rank_order = valid_ids[np.argsort(-vals[valid_ids], kind='stable')]
        rank_arr = np.empty(len(vals), dtype=np.int32)
        rank_arr[rank_order] = np.arange(1, len(rank_order) + 1, dtype=np.int32)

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

        if col == 2 and desc:
            sorted_cand = cand
        elif col == 1:
            secs = d['sectors']
            keys = np.array([secs[int(sid)] for sid in cand])
            order = np.argsort(keys, kind='stable')
            if desc:
                order = order[::-1]
            sorted_cand = cand[order]
        else:
            smat_map = {
                2: mat,
                3: d.get('day_pct'),
                4: d.get('lift'),
                5: d.get('sustain'),
                6: d.get('vol_ratio'),
                7: d.get('breadth'),
            }
            smat = smat_map.get(col, mat)
            if smat is not None:
                raw_v = smat[t, cand].astype(np.float64, copy=False)
                safe_v = np.where(np.isfinite(raw_v), raw_v, -1e9 if desc else 1e9)
                order = np.argsort(-safe_v if desc else safe_v, kind='stable')
                sorted_cand = cand[order]
            else:
                sorted_cand = cand

        # 在默认全量降序状态下，rank_order[:5] 已经在最前面，其余板块紧随其后
        ordered = sorted_cand.tolist()
        if self._sector_preset == 'all' and col == 2 and desc and not kw:
            return [(sid, int(rank_arr[sid])) for sid in ordered]
        return [(sid, int(rank_arr[sid])) for sid in ordered]

    def _draw(self, *args):
        if self.frame is None:
            return
        d = self.frame
        t = self.slider.value()
        k_val = self.sector.currentData()
        k = int(k_val) if k_val is not None else -1
        mode = self.kind_filter.currentData() or 'all'
        metric_mode = self.metric_box.currentData() or 'vwap_bias'
        render_style = self.style_box.currentData() or 'surface'

        self.clock.setText(minute_label(t))
        self.plot.show_frame(d, t, k, mode, metric_mode, render_style)
        self._sync_plot_overlays(d)

        now_ts = time.monotonic()
        if self.plot._interacting and (now_ts - self._last_table_sync_ts) < 0.35:
            return
        self._last_table_sync_ts = now_ts

        self.catch_strip.set_frame(d, t, k, _kind_mask(d, mode), pinned_tracks=self.pinned_tracks)
        auto_highlights = [
            int(item['sid']) for item in self.catch_strip.items
            if item.get('kind') != 'SELECTED' and 0 <= int(item.get('sid', -1)) < len(d['sectors'])
        ]
        self.plot.set_highlighted_sectors(auto_highlights[:5])

        kw = self.search_edit.text().strip().lower()
        sector_sig = (id(d), d.get('version', 0), t, mode, metric_mode, self._sector_preset, self._sector_sort_col, self._sector_sort_desc, kw)
        if sector_sig != self._last_sector_sig:
            sector_rows = self._build_sector_rows(d, t, mode, metric_mode)
            self._syncing_table_sel = True
            try:
                self.top.set_frame(d, t, sector_rows, metric_mode)
                if k >= 0:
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

        stock_sig = (id(d), d.get('version', 0), t, k, metric_mode, self._stock_sort_col, self._stock_sort_desc)
        if stock_sig == self._last_stock_sig:
            return
        self._last_stock_sig = stock_sig

        # 选中板块摘要胶囊
        if 0 <= k < len(d['sectors']):
            mat, _ = _metric_matrix(d, metric_mode)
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
            self.sector_summary.setText(f'尺 {h_s} · 弹 {l_s} · 量 {v_s} · 持 {sus}m · 涨 {b_s} ({cnt}/{sz})')

        ids = d['groups'][k] if 0 <= k < len(d['groups']) else np.array([], dtype=int)
        if len(ids):
            scol = self._stock_sort_col
            sdesc = self._stock_sort_desc
            if scol == 0:
                keys = np.array([d['codes'][int(i)] for i in ids])
                order = np.argsort(keys, kind='stable')
            elif scol == 1:
                keys = np.array([d['names'][int(i)] for i in ids])
                order = np.argsort(keys, kind='stable')
            else:
                mat_map = {
                    2: d.get('prices'),
                    3: d.get('day_pct_stock'),
                    4: d.get('vwap_bias_stock') if d.get('vwap_bias_stock') is not None else d.get('strength'),
                    5: d.get('amounts'),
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
                    safe_vals = np.where(np.isfinite(vals), vals, -1e9 if sdesc else 1e9)
                    order = np.argsort(-safe_vals if sdesc else safe_vals, kind='stable')
                else:
                    order = np.arange(len(ids))
            if scol < 2 and sdesc:
                order = order[::-1]
            new_ids = ids[order]
        else:
            new_ids = ids

        self._syncing_table_sel = True
        try:
            self.stocks.set_frame(d, t, new_ids)
            matched_stk = -1
            if self._selected_stock_code and len(new_ids):
                codes_arr = d.get('codes') or ()
                for r_i, sk in enumerate(new_ids.tolist()):
                    if str(codes_arr[int(sk)]) == self._selected_stock_code:
                        matched_stk = int(sk)
                        idx_st = self.stocks.index(r_i, 0)
                        self.stocks_view.selectionModel().setCurrentIndex(
                            idx_st,
                            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                        )
                        break
            if matched_stk < 0 and self._selected_stock_code:
                self._selected_stock_code = ''
        finally:
            self._syncing_table_sel = False
