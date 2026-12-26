# -*- coding: utf-8 -*-
"""
ats/fusion/tide_pendulum_backtest.py
------------------------------------
全市场多日滚动「潮汐 + 日线定位总闸门 + 钟摆逃逸 + 因果波段状态机」回测验证引擎。

特点：
1. 纯向量化单帧逃逸评估 `evaluate_pendulum_escape_slot_vec()`：5,580 股 `< 2.0ms/帧`，可直接复用于 Stage 3 实时潮汐；
2. 基于 RAMDisk `minute_kline_cache.pkl` + `DailyHistoryCube` 自动发现连续完整交易日，
   逐日以 `< D_k` 日线作为截止日，用 `D_k` 触发信号并用 `D_{k+1}..D_{k+H}` 真实分时/日线逐 K 结算；
3. 内置 A 股 `T+1` 锁定、强势突破洗盘盾、硬止损、反抽受阻减半、双线破位清仓与 `0.15%` 双边摩擦；
4. 输出多维交叉统计（逃逸原型 × 潮汐板块强度 × 触发时段 × 交易日稳定性）与 Markdown + JSON 报告。
"""

from __future__ import annotations

import collections
import datetime
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ats.execution_follow.pendulum_escape import is_strong_uptrend_pullback_shield
from ats.fusion.daily_position_matrix import DailyHistoryCube, DailyPositionMatrix
from ats.fusion.pendulum_pool import (
    REGIME_BREAKDOWN,
    REGIME_ESCAPE_UP,
    REGIME_WASHOUT,
    PendulumAnomalyPool,
    classify_intraday_regime_vec,
)

log = logging.getLogger(__name__)

ESCAPE_TYPE_LABELS: Dict[int, str] = {
    0: "NONE",
    1: "E1_SHAKEOUT",
    2: "E2_COMPRESS",
    3: "E3_BOTTOM_SNAP",
}
ESCAPE_TYPE_CN: Dict[str, str] = {
    "E1_SHAKEOUT": "🎯黄金坑逃逸",
    "E2_COMPRESS": "🚀粘合突破",
    "E3_BOTTOM_SNAP": "⚡低位反包",
}


def _limit_pct_array(codes: Sequence[str], names: Sequence[str] = ()) -> np.ndarray:
    out = np.full(len(codes), 10.0, dtype=np.float32)
    for i, c in enumerate(codes):
        c6 = str(c or "").zfill(6)
        nm = str(names[i] if i < len(names) else "").upper()
        if c6.startswith(("300", "301", "688", "689")):
            out[i] = 20.0
        elif c6.startswith(("920", "8", "4")):
            out[i] = 30.0
        elif "ST" in nm:
            out[i] = 5.0
    return out


def _work_time_ratio_from_hhmm(hhmm_int: int) -> float:
    hh = hhmm_int // 100
    mm = hhmm_int % 100
    mins = hh * 60 + mm
    if mins <= 9 * 60 + 30:
        return 0.05
    if mins <= 11 * 60 + 30:
        elapsed = mins - (9 * 60 + 30)
    elif mins < 13 * 60:
        elapsed = 120
    elif mins <= 15 * 60:
        elapsed = 120 + (mins - 13 * 60)
    else:
        elapsed = 240
    return max(0.05, min(1.0, elapsed / 240.0))


def _sector_fs_bucket(fs: float) -> str:
    if fs >= 65.0:
        return "强主线(fs>=65)"
    if fs >= 45.0:
        return "次主线(45~65)"
    return "非主线(fs<45)"


def _time_bucket(hhmm_int: int) -> str:
    if hhmm_int < 1130:
        return "早盘(10:15~11:30)"
    if hhmm_int < 1400:
        return "午盘(13:00~14:00)"
    return "尾盘(14:00~14:57)"


def compute_best_sector_fs_at_slot(snap: Dict[str, Any], slot: int) -> Tuple[np.ndarray, np.ndarray]:
    """
    向量化计算当前分钟槽每只股票所属最强潮汐板块的 follow_score (0..100) 与板块索引。
    返回 (best_fs: float32[N], best_sec_idx: int32[N])。
    """
    codes = snap.get("codes") or ()
    sectors = snap.get("sectors") or ()
    n_stk = len(codes)
    n_sec = len(sectors)
    best_fs = np.zeros(n_stk, dtype=np.float32)
    best_idx = np.full(n_stk, -1, dtype=np.int32)
    if n_stk == 0 or n_sec == 0:
        return best_fs, best_idx

    sec_score_m = snap.get("sector_score")
    if sec_score_m is None or slot >= len(sec_score_m):
        return best_fs, best_idx

    sc_arr = np.asarray(sec_score_m[slot], dtype=np.float32)
    valid_sec = np.isfinite(sc_arr)
    sc_safe = np.where(valid_sec, sc_arr, 0.0)
    sec_tier_m = snap.get("sector_tier")
    st_arr = np.asarray(sec_tier_m[slot], dtype=np.int32) if sec_tier_m is not None else np.zeros(n_sec, dtype=np.int32)
    sec_peers_m = snap.get("sector_peers")
    sp_arr = np.asarray(sec_peers_m[slot], dtype=np.float32) if sec_peers_m is not None else np.zeros(n_sec, dtype=np.float32)
    sec_vb_m = snap.get("vwap_bias")
    svb_arr = np.nan_to_num(np.asarray(sec_vb_m[slot], dtype=np.float32), nan=0.0) if sec_vb_m is not None else np.zeros(n_sec, dtype=np.float32)
    sec_follow_m = snap.get("sector_follow")
    sf_arr = np.asarray(sec_follow_m[slot], dtype=bool) if sec_follow_m is not None else np.zeros(n_sec, dtype=bool)

    tier_lut = np.array([0.0, 10.0, 20.0, 15.0, -18.0, -35.0], dtype=np.float32)
    t_bonus = tier_lut[np.clip(st_arr, 0, len(tier_lut) - 1)]
    fs_sec = np.clip(
        sc_safe * 0.70 + t_bonus + np.minimum(sp_arr, 15.0) * 1.0 + np.clip(svb_arr * 8.0, -8.0, 12.0) + np.where(sf_arr, 8.0, 0.0),
        0.0, 100.0,
    ).astype(np.float32)
    fs_sec = np.where(valid_sec, fs_sec, 0.0)

    stk_ids = snap.get("stock_ids")
    sec_ids = snap.get("sector_ids")
    if stk_ids is not None and sec_ids is not None and len(stk_ids) == len(sec_ids) and len(stk_ids) > 0:
        edge_fs = fs_sec[sec_ids]
        # 按分数升序写入，确保最高分覆盖低分（纯 NumPy 零 Python 循环）
        order = np.argsort(edge_fs, kind="mergesort")
        best_fs[stk_ids[order]] = edge_fs[order]
        best_idx[stk_ids[order]] = sec_ids[order]
    else:
        for s_i, grp in enumerate(snap.get("groups") or ()):
            f_val = float(fs_sec[s_i])
            if f_val <= 0.0 or not len(grp):
                continue
            g_arr = np.asarray(grp, dtype=np.int32)
            upd = f_val > best_fs[g_arr]
            if np.any(upd):
                tgt = g_arr[upd]
                best_fs[tgt] = f_val
                best_idx[tgt] = s_i
    return best_fs, best_idx


def evaluate_pendulum_escape_slot_vec(
    *,
    px: np.ndarray,
    day_high: np.ndarray,
    day_low: np.ndarray,
    vw: np.ndarray,
    vw_prev: np.ndarray,
    cum_vol: np.ndarray,
    cum_amt: np.ndarray,
    obv: np.ndarray,
    maobv: np.ndarray,
    hhmm_int: int,
    work_ratio: float,
    daily_mat: DailyPositionMatrix,
    limit_pct: Optional[np.ndarray] = None,
    allow_intraday_strong: bool = True,
) -> Dict[str, np.ndarray]:
    """
    全市场纯 NumPy 向量化钟摆逃逸检测（5,580 股 `< 2.0ms/帧`）。
    与 `ats/execution_follow/pendulum_escape.py:detect_pendulum_escape_bar` 严格同源口径。
    """
    n = len(px)
    esc_type = np.zeros(n, dtype=np.uint8)
    esc_score = np.zeros(n, dtype=np.float32)

    # 实时合成 3V / 5V / 20V
    safe_cum_v = np.maximum(np.nan_to_num(cum_vol, nan=0.0), 0.0)
    safe_cum_a = np.maximum(np.nan_to_num(cum_amt, nan=0.0), 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        tv3 = daily_mat.hist_vol_2 + safe_cum_v
        tv5 = daily_mat.hist_vol_4 + safe_cum_v
        tv20 = daily_mat.hist_vol_19 + safe_cum_v
        v3 = np.where(tv3 > 0.0, (daily_mat.hist_pv_2 + safe_cum_a) / tv3, 0.0).astype(np.float32)
        v5 = np.where(tv5 > 0.0, (daily_mat.hist_pv_4 + safe_cum_a) / tv5, 0.0).astype(np.float32)
        v20 = np.where(tv20 > 0.0, (daily_mat.hist_pv_19 + safe_cum_a) / tv20, 0.0).astype(np.float32)

    px_f = np.nan_to_num(px, nan=0.0).astype(np.float32)
    hi_f = np.nan_to_num(day_high, nan=0.0).astype(np.float32)
    lo_f = np.nan_to_num(day_low, nan=0.0).astype(np.float32)
    vw_f = np.nan_to_num(vw, nan=0.0).astype(np.float32)
    vwp_f = np.nan_to_num(vw_prev, nan=0.0).astype(np.float32)
    obv_f = np.nan_to_num(obv, nan=0.0)
    maobv_f = np.nan_to_num(maobv, nan=0.0)

    # 基础有效性 + 日线总闸门 + OBV 强
    base = (
        daily_mat.entry_gate_ok
        & np.isfinite(px) & (px_f > 0.0)
        & (vw_f > 0.0) & (lo_f > 0.0) & (hi_f > 0.0)
        & (obv_f >= maobv_f)
    )
    if limit_pct is not None:
        with np.errstate(divide="ignore", invalid="ignore"):
            day_pct = np.where(daily_mat.prev_close > 0.0, (px_f / daily_mat.prev_close - 1.0) * 100.0, 0.0)
        base &= day_pct < (limit_pct - 0.35)

    with np.errstate(divide="ignore", invalid="ignore"):
        vwap_bias_pct = np.where(vw_f > 0.0, (px_f / vw_f - 1.0) * 100.0, 99.0)
        v5_bias_pct = np.where(v5 > 0.0, (px_f / v5 - 1.0) * 100.0, 0.0)
        vw_slope_pct = np.where(vwp_f > 0.0, (vw_f - vwp_f) / vwp_f * 100.0, 0.0)
        rebound_pct = np.where(lo_f > 0.0, (px_f - lo_f) / lo_f * 100.0, 0.0)
        rng = np.maximum(hi_f - lo_f, 1e-6)
        close_pos = (px_f - lo_f) / rng
        bias20_cur = np.where(daily_mat.ma20_prev > 0.0, (px_f / daily_mat.ma20_prev - 1.0) * 100.0, daily_mat.bias20_prev_pct)
        wr = max(0.05, float(work_ratio))
        vol_ratio = np.where(daily_mat.avg_vol_5d > 0.0, (safe_cum_v / wr) / daily_mat.avg_vol_5d, 1.0)

        # 多日均价带粘合度
        pos_v3 = np.where(v3 > 0.0, v3, np.nan)
        pos_v5 = np.where(v5 > 0.0, v5, np.nan)
        pos_v20 = np.where(v20 > 0.0, v20, np.nan)
        mx_b = np.fmax(np.fmax(pos_v3, pos_v5), pos_v20)
        mn_b = np.fmin(np.fmin(pos_v3, pos_v5), pos_v20)
        band_spread_pct = np.where(np.isfinite(mx_b) & np.isfinite(mn_b) & (px_f > 0.0), (mx_b - mn_b) / px_f * 100.0, 99.0)

        # min_anchor for E1 shakeout
        inf_m5 = np.where(daily_mat.ma5_prev > 0.0, daily_mat.ma5_prev, np.inf)
        inf_m10 = np.where(daily_mat.ma10_prev > 0.0, daily_mat.ma10_prev, np.inf)
        inf_m20 = np.where(daily_mat.ma20_prev > 0.0, daily_mat.ma20_prev, np.inf)
        inf_v3 = np.where(v3 > 0.0, v3, np.inf)
        inf_v5 = np.where(v5 > 0.0, v5, np.inf)
        inf_v20 = np.where(v20 > 0.0, v20, np.inf)
        min_anchor = np.minimum(np.minimum(np.minimum(inf_m5, inf_m10), np.minimum(inf_m20, inf_v3)), np.minimum(inf_v5, inf_v20))
        min_anchor = np.where(np.isfinite(min_anchor), min_anchor, vw_f)
        max_vw_anchor = np.maximum(np.maximum(vw_f, v3), v5)

    anti_chase = (vwap_bias_pct <= 2.2) & (v5_bias_pct <= 4.5)
    base &= anti_chase

    is_tail = hhmm_int >= 1400
    is_tail_e3 = hhmm_int >= 1420
    in_win_e1 = is_tail | (allow_intraday_strong & (hhmm_int >= 1015) & (close_pos >= 0.80) & (vol_ratio >= 1.50))
    in_win_e2 = is_tail | (allow_intraday_strong & (hhmm_int >= 1015) & (vol_ratio >= 1.40))
    vr_ok = (daily_mat.avg_vol_5d <= 0.0) | (vol_ratio >= 1.20)
    reclaim_m20 = (daily_mat.ma20_prev <= 0.0) | (px_f >= daily_mat.ma20_prev * 0.992)

    # E1_SHAKEOUT (1)
    m_e1 = (
        base
        & in_win_e1
        & (daily_mat.ma_spread_pct <= 4.0)
        & (daily_mat.ma20_slope_5d_pct >= -2.8)
        & (lo_f < min_anchor * 0.988)
        & (rebound_pct >= 2.2)
        & (close_pos >= 0.65)
        & (px_f >= vw_f * 0.998)
        & ((v3 <= 0.0) | (px_f >= v3 * 0.998))
        & ((v5 <= 0.0) | (px_f >= v5 * 0.995))
        & reclaim_m20
        & vr_ok
    )
    score_e1 = np.clip(
        68.0 + np.minimum(15.0, rebound_pct * 2.0) + np.minimum(12.0, np.maximum(0.0, vol_ratio - 1.0) * 10.0) + (5.0 if is_tail else 0.0),
        0.0, 100.0,
    ).astype(np.float32)

    # E2_COMPRESS (2)
    m_e2 = (
        base
        & (~m_e1)
        & in_win_e2
        & (daily_mat.ma_spread_pct <= 3.0)
        & (band_spread_pct <= 2.8)
        & (daily_mat.ma20_slope_5d_pct >= -1.8)
        & (bias20_cur >= -1.5) & (bias20_cur <= 4.5)
        & (px_f >= max_vw_anchor * 0.998)
        & ((v20 <= 0.0) | (px_f >= v20 * 0.995))
        & (vwap_bias_pct >= 0.0) & (vwap_bias_pct <= 1.8)
        & (vw_slope_pct >= -0.01)
        & (close_pos >= 0.65)
        & vr_ok
    )
    score_e2 = np.clip(
        62.0 + np.minimum(15.0, (3.0 - np.minimum(daily_mat.ma_spread_pct, band_spread_pct)) * 5.0)
        + np.minimum(12.0, np.maximum(0.0, vol_ratio - 1.0) * 8.0) + (5.0 if is_tail else 0.0),
        0.0, 100.0,
    ).astype(np.float32)

    # E3_BOTTOM_SNAP (3)
    m_e3 = (
        base
        & (~m_e1) & (~m_e2)
        & is_tail_e3
        & daily_mat.is_low_reversal
        & (daily_mat.td_sell <= 3)
        & (rebound_pct >= 3.2)
        & (close_pos >= 0.78)
        & (px_f >= max_vw_anchor * 0.998)
    )
    score_e3 = np.clip(
        60.0 + np.minimum(20.0, rebound_pct * 2.5) + np.minimum(10.0, np.abs(daily_mat.bias20_prev_pct) * 0.8),
        0.0, 100.0,
    ).astype(np.float32)

    esc_type = np.where(m_e1, 1, np.where(m_e2, 2, np.where(m_e3, 3, 0))).astype(np.uint8)
    esc_score = np.where(m_e1, score_e1, np.where(m_e2, score_e2, np.where(m_e3, score_e3, 0.0))).astype(np.float32)

    return {
        "escape_type": esc_type,
        "escape_score": esc_score,
        "v3": v3,
        "v5": v5,
        "v20": v20,
        "vol_ratio": vol_ratio.astype(np.float32),
        "rebound_pct": rebound_pct.astype(np.float32),
        "close_pos": close_pos.astype(np.float32),
        "band_spread_pct": band_spread_pct.astype(np.float32),
    }


def discover_cache_days(
    cache: Dict[str, Any],
    *,
    min_stocks: int = 500,
    min_avg_bars: float = 25.0,
) -> List[str]:
    """自动识别 minute_kline_cache.pkl 中覆盖率完整的连续交易日（自动跳过稀疏残缺日）。"""
    store = cache.get("data") if isinstance(cache.get("data"), dict) else cache
    if not isinstance(store, dict) or not store:
        return []
    sample_codes = list(store.keys())[:400]
    day_stock_cnt: Dict[str, int] = collections.defaultdict(int)
    day_bar_cnt: Dict[str, int] = collections.defaultdict(int)
    scale = len(store) / max(1, len(sample_codes))
    for c in sample_codes:
        arr = store.get(c)
        if arr is None or len(arr) == 0:
            continue
        names = getattr(getattr(arr, "dtype", None), "names", None) or ()
        if "time" not in names:
            continue
        ts_arr = arr["time"].astype(np.int64)
        ts_arr = ts_arr[ts_arr > 0]
        if len(ts_arr) == 0:
            continue
        t_sec = np.where(ts_arr > 5e11, ts_arr / 1000.0, ts_arr.astype(np.float64))
        day_ints = ((t_sec + 8 * 3600.0) // 86400.0).astype(np.int64)
        uniq, cnts = np.unique(day_ints, return_counts=True)
        for di, cnt in zip(uniq.tolist(), cnts.tolist()):
            ds = (datetime.date(1970, 1, 1) + datetime.timedelta(days=int(di))).strftime("%Y-%m-%d")
            day_stock_cnt[ds] += 1
            day_bar_cnt[ds] += int(cnt)

    good: List[str] = []
    for ds in sorted(day_stock_cnt.keys()):
        est_stocks = day_stock_cnt[ds] * scale
        avg_bars = day_bar_cnt[ds] / max(1, day_stock_cnt[ds])
        if est_stocks >= min_stocks and avg_bars >= min_avg_bars:
            good.append(ds)
    return good


@dataclass
class BacktestTradeRecord:
    signal_date: str
    entry_hhmm: str
    code: str
    name: str
    escape_type: str
    score: float
    entry_price: float
    sector_name: str
    sector_fs: float
    sector_fs_bucket: str
    time_bucket: str
    vol_ratio: float
    rebound_pct: float
    close_pos: float
    tide_anomaly: float
    t1_open_pct: float
    t1_high_pct: float
    t1_close_pct: float
    t1_mae_pct: float
    t1_limit_up: bool
    exit_date: str
    exit_hhmm: str
    exit_rule: str
    gross_wave_pnl_pct: float
    net_wave_pnl_pct: float


def _aggregate_group(trades: Sequence[BacktestTradeRecord]) -> Dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {
            "count": 0, "win_rate_pct": 0.0, "profit_factor": 0.0,
            "avg_net_pnl_pct": 0.0, "avg_win_pct": 0.0, "avg_loss_pct": 0.0,
            "avg_t1_open_pct": 0.0, "avg_t1_high_pct": 0.0,
            "t1_hit_3pct_rate": 0.0, "t1_hit_5pct_rate": 0.0, "t1_limit_up_rate": 0.0,
            "max_loss_pct": 0.0,
        }
    pnls = [t.net_wave_pnl_pct for t in trades]
    wins = [p for p in pnls if p > 0.0]
    losses = [p for p in pnls if p <= 0.0]
    sum_w = sum(wins)
    sum_l = abs(sum(losses))
    pf = round(sum_w / sum_l, 2) if sum_l > 1e-6 else (99.0 if sum_w > 0 else 0.0)
    return {
        "count": n,
        "win_rate_pct": round(len(wins) / n * 100.0, 1),
        "profit_factor": pf,
        "avg_net_pnl_pct": round(sum(pnls) / n, 3),
        "avg_win_pct": round(sum_w / len(wins), 2) if wins else 0.0,
        "avg_loss_pct": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "avg_t1_open_pct": round(sum(t.t1_open_pct for t in trades) / n, 2),
        "avg_t1_high_pct": round(sum(t.t1_high_pct for t in trades) / n, 2),
        "t1_hit_3pct_rate": round(sum(1 for t in trades if t.t1_high_pct >= 3.0) / n * 100.0, 1),
        "t1_hit_5pct_rate": round(sum(1 for t in trades if t.t1_high_pct >= 5.0) / n * 100.0, 1),
        "t1_limit_up_rate": round(sum(1 for t in trades if t.t1_limit_up) / n * 100.0, 1),
        "max_loss_pct": round(min(pnls), 2),
    }


def _simulate_forward_wave_exit(
    *,
    code: str,
    entry_price: float,
    entry_day_idx: int,
    all_days: Sequence[str],
    snaps_by_day: Dict[str, Dict[str, Any]],
    code_idx_by_day: Dict[str, Dict[str, int]],
    daily_cube: DailyHistoryCube,
    limit_pct_val: float,
    minutes_arr: Sequence[int],
    friction_pct: float,
    hold_max_days: int,
    exit_mode: str = "strict",
) -> Tuple[float, float, float, float, bool, str, str, str, float, float]:
    """
    严格因果 T+1..T+H 波段退出模拟（优先使用真实分钟缓存，超出分钟缓存天数时用日线收盘结算）。
    exit_mode:
      - "strict": 原基线（4根破VW&3V即走，无早盘保护与移动锁盈）
      - "profit_lock": T+1早盘15分钟防错杀 + 冲高+3%/+5%移动锁盈 + 6根真破位清仓
      - "strong_stay": 继承 profit_lock + T+1尾盘14:35强留弱走（弱势未站稳VW离场）
    返回: (t1_open_pct, t1_high_pct, t1_close_pct, t1_mae_pct, t1_limit_up,
           exit_date, exit_hhmm, exit_rule, gross_pnl_pct, net_pnl_pct)
    """
    mode = str(exit_mode or "strict").lower()
    if mode in ("profit_lock", "strong_stay"):
        hard_stop_pct = -7.5 if limit_pct_val >= 19.5 else -5.5
    elif mode == "t1_surge_lock":
        hard_stop_pct = -5.0 if limit_pct_val >= 19.5 else -3.5
    else:
        hard_stop_pct = -5.0 if limit_pct_val >= 19.5 else -3.5
    cat_stop_pct = -7.0 if limit_pct_val >= 19.5 else -5.0
    t1_open_pct = 0.0
    t1_high_pct = 0.0
    t1_close_pct = 0.0
    t1_mae_pct = 0.0
    t1_limit_up = False

    remaining_ratio = 1.0
    realized_pnl = 0.0
    exit_date = ""
    exit_hhmm = ""
    exit_rule = "HOLD_END"
    last_px = entry_price
    peak_pnl_pct = 0.0
    half_tp_done = False

    # 连续 OBV 状态（从 T+1 首根重新跟踪）
    obv_val = 0.0
    obv_win: collections.deque = collections.deque(maxlen=30)
    obv_sum = 0.0
    prev_px = entry_price

    # 按真实连续交易日历推进（避免跳过分钟缓存缺口日，如 12-15 -> 12-21）
    sig_date = all_days[entry_day_idx]
    max_h = max(1, hold_max_days)
    if sig_date in daily_cube.dates:
        pos_in_cube = daily_cube.dates.index(sig_date)
        forward_days = list(daily_cube.dates[pos_in_cube + 1: pos_in_cube + 1 + max_h])
    else:
        forward_days = list(all_days[entry_day_idx + 1: entry_day_idx + 1 + max_h])

    for h_step, ds in enumerate(forward_days, start=1):
        snap = snaps_by_day.get(ds)
        c_map = code_idx_by_day.get(ds) or {}
        stk_i = c_map.get(code)
        if snap is None or stk_i is None:
            # 超出分钟缓存或缺口日 -> 用日线立方体兜底
            ci = daily_cube.code_to_idx.get(code)
            if ci is not None and ds in daily_cube.dates:
                ri = daily_cube.dates.index(ds)
                c_day = float(daily_cube.close[ri, ci])
                if np.isfinite(c_day) and c_day > 0.0:
                    o_d = float(daily_cube.open[ri, ci])
                    h_d = float(daily_cube.high[ri, ci])
                    l_d = float(daily_cube.low[ri, ci])
                    prev_c_d = float(daily_cube.close[ri - 1, ci]) if ri > 0 else entry_price
                    if not (np.isfinite(prev_c_d) and prev_c_d > 0.0):
                        prev_c_d = entry_price
                    last_px = c_day
                    if h_step == 1:
                        t1_open_pct = (o_d / entry_price - 1.0) * 100.0 if o_d > 0 else 0.0
                        t1_high_pct = (h_d / entry_price - 1.0) * 100.0 if h_d > 0 else 0.0
                        t1_mae_pct = (l_d / entry_price - 1.0) * 100.0 if l_d > 0 else 0.0
                        t1_close_pct = (c_day / entry_price - 1.0) * 100.0
                        t1_limit_up = bool(((h_d / prev_c_d - 1.0) * 100.0) >= (limit_pct_val - 0.35))
                    if l_d > 0.0 and ((l_d / entry_price - 1.0) * 100.0) <= hard_stop_pct:
                        realized_pnl += remaining_ratio * hard_stop_pct
                        remaining_ratio = 0.0
                        exit_date, exit_hhmm, exit_rule = ds, "15:00", "S3_HARD_STOP_DAILY"
                        break
            continue

        latest = int(snap.get("latest", -1))
        if latest < 0:
            continue
        px_col = snap["prices"][:latest + 1, stk_i]
        vol_src = snap.get("raw_vol")
        if vol_src is None:
            vol_src = snap.get("volumes")
        vol_col = vol_src[:latest + 1, stk_i] if vol_src is not None else np.zeros(latest + 1)
        vwap_src = snap.get("vwap_today")
        vwap_col = vwap_src[:latest + 1, stk_i] if vwap_src is not None else None
        vb_col = snap["vwap_bias_stock"][:latest + 1, stk_i] if snap.get("vwap_bias_stock") is not None else np.zeros(latest + 1)
        dp_col = snap["day_pct_stock"][:latest + 1, stk_i] if snap.get("day_pct_stock") is not None else np.zeros(latest + 1)
        v3_col = snap["vwap_3d"] if snap.get("vwap_3d") is not None else None
        v3_base = float(v3_col[stk_i]) if (v3_col is not None and stk_i < len(v3_col) and np.isfinite(v3_col[stk_i])) else 0.0

        valid_idx = np.flatnonzero(np.isfinite(px_col) & (px_col > 0.0))
        if len(valid_idx) == 0:
            continue

        if h_step == 1:
            p_open = float(px_col[valid_idx[0]])
            p_hi = float(np.nanmax(px_col[valid_idx]))
            p_lo = float(np.nanmin(px_col[valid_idx]))
            p_cl = float(px_col[valid_idx[-1]])
            t1_open_pct = (p_open / entry_price - 1.0) * 100.0
            t1_high_pct = (p_hi / entry_price - 1.0) * 100.0
            t1_mae_pct = (p_lo / entry_price - 1.0) * 100.0
            t1_close_pct = (p_cl / entry_price - 1.0) * 100.0
            max_dp = float(np.nanmax(np.where(np.isfinite(dp_col[valid_idx]), dp_col[valid_idx], 0.0)))
            t1_limit_up = bool(max_dp >= limit_pct_val - 0.35)

        below_vw_v3_run = 0
        below_vw_run = 0
        reject_state = "ABOVE"
        below_arm = 0
        reb_peak = 0.0
        day_reject_cnt = 0
        vw_hist: List[float] = []
        day_prev_close = float(px_col[valid_idx[0]]) / max(0.01, 1.0 + float(dp_col[valid_idx[0]]) / 100.0) if np.isfinite(dp_col[valid_idx[0]]) else entry_price

        for s in valid_idx.tolist():
            p_s = float(px_col[s])
            last_px = p_s
            vb_s = float(vb_col[s]) if np.isfinite(vb_col[s]) else 0.0
            vw_raw = float(vwap_col[s]) if (vwap_col is not None and np.isfinite(vwap_col[s]) and vwap_col[s] > 0.0) else 0.0
            vw_s = vw_raw if vw_raw > 0.0 else (p_s / (1.0 + vb_s / 100.0) if (1.0 + vb_s / 100.0) > 0.1 else p_s)
            vw_hist.append(vw_s)
            v_s = max(0.0, float(vol_col[s])) if np.isfinite(vol_col[s]) else 0.0
            if p_s > prev_px:
                obv_val += v_s
            elif p_s < prev_px:
                obv_val -= v_s
            prev_px = p_s
            if len(obv_win) == obv_win.maxlen:
                obv_sum -= obv_win[0]
            obv_win.append(obv_val)
            obv_sum += obv_val
            maobv_s = obv_sum / len(obv_win) if obv_win else obv_val

            vw_p = vw_hist[max(0, len(vw_hist) - 11)]
            vw_slope = ((vw_s - vw_p) / vw_p * 100.0) if vw_p > 0.0 else 0.0
            m_val = int(minutes_arr[s]) if s < len(minutes_arr) else 600
            hm_s = f"{m_val // 60:02d}:{m_val % 60:02d}"
            hhmm_s = (m_val // 60) * 100 + (m_val % 60)

            pnl_s = (p_s / entry_price - 1.0) * 100.0
            if pnl_s > peak_pnl_pct:
                peak_pnl_pct = pnl_s
            dp_s = float(dp_col[s]) if (s < len(dp_col) and np.isfinite(dp_col[s])) else 0.0

            if mode == "t1_surge_lock":
                if h_step == 1 and hhmm_s < 940:
                    if pnl_s <= cat_stop_pct:
                        realized_pnl += remaining_ratio * pnl_s
                        remaining_ratio = 0.0
                        exit_date, exit_hhmm, exit_rule = ds, hm_s, "S3_HARD_STOP"
                        break
                    continue
                if pnl_s <= hard_stop_pct:
                    realized_pnl += remaining_ratio * pnl_s
                    remaining_ratio = 0.0
                    exit_date, exit_hhmm, exit_rule = ds, hm_s, "S3_HARD_STOP"
                    break
                # 冲高机械分批锁盈（未封板 >= +2.8% 先落袋 50%，并上移保本止损至 +0.25%）
                if remaining_ratio > 0.6 and dp_s < (limit_pct_val - 0.5) and pnl_s >= 2.8:
                    realized_pnl += 0.5 * pnl_s
                    remaining_ratio = 0.5
                    half_tp_done = True
                if half_tp_done and pnl_s <= 0.25:
                    realized_pnl += remaining_ratio * pnl_s
                    remaining_ratio = 0.0
                    exit_date, exit_hhmm, exit_rule = ds, hm_s, "S1_BE_LOCK"
                    break
                if peak_pnl_pct >= 2.0 and (peak_pnl_pct - pnl_s) >= 0.9 and (p_s < vw_s * 0.999 or obv_val < maobv_s):
                    realized_pnl += remaining_ratio * pnl_s
                    remaining_ratio = 0.0
                    exit_date, exit_hhmm, exit_rule = ds, hm_s, "S1_TRAIL_TP"
                    break
            else:
                if pnl_s <= hard_stop_pct:
                    realized_pnl += remaining_ratio * pnl_s
                    remaining_ratio = 0.0
                    exit_date, exit_hhmm, exit_rule = ds, hm_s, "S3_HARD_STOP"
                    break

                # 早盘 15 分钟防错杀（仅保留极端硬止损）
                if mode in ("profit_lock", "strong_stay") and h_step == 1 and hhmm_s < 945:
                    continue

                # 冲高移动锁盈
                if mode in ("profit_lock", "strong_stay"):
                    if peak_pnl_pct >= 5.0 and p_s < vw_s * 0.9985:
                        realized_pnl += remaining_ratio * pnl_s
                        remaining_ratio = 0.0
                        exit_date, exit_hhmm, exit_rule = ds, hm_s, "S1_PROFIT_LOCK"
                        break
                    if peak_pnl_pct >= 3.0 and (peak_pnl_pct - pnl_s) >= 1.5 and p_s < vw_s * 0.9985 and obv_val < maobv_s:
                        realized_pnl += remaining_ratio * pnl_s
                        remaining_ratio = 0.0
                        exit_date, exit_hhmm, exit_rule = ds, hm_s, "S1_PROFIT_LOCK"
                        break

            shield = is_strong_uptrend_pullback_shield(
                price=p_s, vw=vw_s, v3=v3_base, prev_close=day_prev_close,
                vw_slope_pct=vw_slope, obv=obv_val, maobv=maobv_s,
            )

            # 反抽受阻减半（仅未减仓且未开启洗盘盾）
            if remaining_ratio > 0.6 and not shield:
                if reject_state == "ABOVE":
                    if p_s < vw_s * 0.9985:
                        below_arm += 1
                        if below_arm >= 2:
                            reject_state = "BELOW_ARMED"
                    else:
                        below_arm = 0
                elif reject_state == "BELOW_ARMED":
                    if p_s >= vw_s * 0.9975:
                        reject_state = "TOUCHING"
                        reb_peak = p_s
                elif reject_state == "TOUCHING":
                    if p_s >= vw_s * 1.0025:
                        reject_state = "ABOVE"
                        below_arm = 0
                    else:
                        reb_peak = max(reb_peak, p_s)
                        if ((vw_slope <= 0.02) or (obv_val < maobv_s)) and p_s < reb_peak * 0.997 and p_s < vw_s * 0.9985:
                            day_reject_cnt += 1
                            reject_state = "BELOW_ARMED"
                            if day_reject_cnt >= 2:
                                realized_pnl += 0.5 * pnl_s
                                remaining_ratio = 0.5

            if p_s < vw_s * 0.9985:
                below_vw_run += 1
            else:
                below_vw_run = 0
            if not shield and p_s < vw_s * 0.9985 and v3_base > 0.0 and p_s < v3_base * 0.9985:
                below_vw_v3_run += 1
            else:
                below_vw_v3_run = 0

            break_need = 6 if mode in ("profit_lock", "strong_stay") else (5 if mode == "t1_surge_lock" else 4)
            if mode == "t1_surge_lock" and h_step == 1 and hhmm_s < 945:
                below_vw_v3_run = 0
                below_vw_run = 0
            if (below_vw_v3_run >= break_need and obv_val < maobv_s) or (remaining_ratio <= 0.55 and not shield and below_vw_run >= 6 and obv_val < maobv_s):
                realized_pnl += remaining_ratio * pnl_s
                remaining_ratio = 0.0
                exit_date, exit_hhmm = ds, hm_s
                exit_rule = "S2_BREAK" if below_vw_v3_run >= break_need else "S2_REDUCED_EXIT"
                break

            # 强留弱走：T+1 尾盘未能站稳 VW 且浮盈 < +0.5% 机械离场
            if mode in ("strong_stay", "t1_surge_lock") and h_step == 1 and 1440 <= hhmm_s <= 1455:
                if p_s < vw_s and pnl_s < 0.5:
                    realized_pnl += remaining_ratio * pnl_s
                    remaining_ratio = 0.0
                    exit_date, exit_hhmm, exit_rule = ds, hm_s, "S2_WEAK_EOD"
                    break

        if remaining_ratio <= 0.0:
            break

    if remaining_ratio > 0.0:
        end_pnl = (last_px / entry_price - 1.0) * 100.0
        realized_pnl += remaining_ratio * end_pnl
        exit_date = forward_days[-1] if forward_days else sig_date
        exit_hhmm = "15:00"
        exit_rule = f"HORIZON_T{len(forward_days)}"

    gross = round(realized_pnl, 3)
    net = round(realized_pnl - float(friction_pct), 3)
    return (
        round(t1_open_pct, 2), round(t1_high_pct, 2), round(t1_close_pct, 2), round(t1_mae_pct, 2),
        t1_limit_up, exit_date, exit_hhmm, exit_rule, gross, net,
    )


def _enrich_anchors_from_daily_cube(
    members: Dict[str, Any],
    anchors: Optional[Dict[str, Dict[str, float]]],
    daily_cube: DailyHistoryCube,
    ds: str,
) -> Tuple[Dict[str, Dict[str, float]], DailyPositionMatrix]:
    """
    严格因果从 DailyHistoryCube (< ds) 补齐缺失的历史 prev_anchors，
    确保 12-11/14/15/21 等早期缓存日拥有真实 prev_close/prev_high/prev_low 与板块强度。
    """
    out_anc: Dict[str, Dict[str, float]] = dict(anchors or {})
    codes = tuple(sorted(members.keys()))
    dmat = daily_cube.slice_for_day(codes, ds)
    for i, c in enumerate(codes):
        cur = out_anc.get(c)
        if cur and float(cur.get("prev_close") or 0.0) > 0.0:
            continue
        if bool(dmat.valid_mask[i]) and float(dmat.prev_close[i]) > 0.0:
            out_anc[c] = {
                "prev_close": float(dmat.prev_close[i]),
                "prev_high": float(dmat.prev_high[i]) if float(dmat.prev_high[i]) > 0.0 else float(dmat.prev_close[i]),
                "prev_low": float(dmat.prev_low[i]) if float(dmat.prev_low[i]) > 0.0 else float(dmat.prev_close[i]),
            }
    return out_anc, dmat


class RollingMultiDayBacktester:
    """基于本地缓存连续多日分时 + 日线立方体的全市场梯度滚动因果回测框架。"""

    @staticmethod
    def _build_day_snapshots(
        cache: Dict[str, Any],
        daily_cube: DailyHistoryCube,
        all_days: Sequence[str],
        *,
        ind_map: Optional[Dict[str, str]] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, int]], Dict[str, Dict[str, float]]]:
        from ats.fusion.market_tide import TideDay, read_industry_map, read_roster_and_anchors

        ind = ind_map if ind_map is not None else read_industry_map()
        snaps_by_day: Dict[str, Dict[str, Any]] = {}
        code_idx_by_day: Dict[str, Dict[str, int]] = {}
        breadth_by_day: Dict[str, Dict[str, float]] = {}

        for ds in all_days:
            if progress_cb:
                progress_cb(f"构建潮汐日快照 {ds}...")
            members, roster, anchors = read_roster_and_anchors(".", ds)
            anchors, dmat = _enrich_anchors_from_daily_cube(members, anchors, daily_cube, ds)
            td = TideDay(ds, members, roster, industry_map=ind, prev_anchors=anchors)
            td.import_cache(cache)
            td.calculate()

            # 补齐缺失的 vwap_3d / vwap_5d（仅使用 < ds 历史量额）
            dmat_map = {c: i for i, c in enumerate(dmat.codes)}
            for j, c in enumerate(td.codes):
                di = dmat_map.get(c)
                if di is None:
                    continue
                if not (np.isfinite(td.vwap_3d[j]) and td.vwap_3d[j] > 0.0) and dmat.hist_vol_2[di] > 0.0:
                    td.vwap_3d[j] = float(dmat.hist_pv_2[di] / dmat.hist_vol_2[di])
                if not (np.isfinite(td.vwap_5d[j]) and td.vwap_5d[j] > 0.0) and dmat.hist_vol_4[di] > 0.0:
                    td.vwap_5d[j] = float(dmat.hist_pv_4[di] / dmat.hist_vol_4[di])

            snap = td.snapshot(include_heavy=True)
            # 附加未前向填充的原始 bar 量额、精确累积 VWAP 与高低价（不破坏 snapshot() 原契约）
            snap["raw_vol"] = td.raw_vol.copy()
            snap["raw_amt"] = td.raw_amt.copy()
            snap["vwap_today"] = td.vwap_today.copy()
            if getattr(td, "raw_high", None) is not None:
                snap["raw_high"] = td.raw_high.copy()
            if getattr(td, "raw_low", None) is not None:
                snap["raw_low"] = td.raw_low.copy()
            snaps_by_day[ds] = snap
            code_idx_by_day[ds] = {c: i for i, c in enumerate(snap["codes"])}

            lat = int(snap.get("latest", -1))
            if lat >= 0 and snap.get("day_pct_stock") is not None:
                dp_end = np.asarray(snap["day_pct_stock"][lat], dtype=np.float32)
                fin = np.isfinite(dp_end)
                if int(fin.sum()) < 10:
                    # 早期低覆盖缓存日（如 12-11/14/15）用 < ds 的真实 prev_close 补算涨跌宽度
                    px_end = np.asarray(snap["prices"][lat], dtype=np.float32)
                    pc_vec = np.array(
                        [float(anchors.get(c, {}).get("prev_close") or 0.0) for c in snap["codes"]],
                        dtype=np.float32,
                    )
                    ok_calc = np.isfinite(px_end) & (px_end > 0.0) & np.isfinite(pc_vec) & (pc_vec > 0.0)
                    with np.errstate(divide="ignore", invalid="ignore"):
                        dp_calc = np.where(ok_calc, (px_end / pc_vec - 1.0) * 100.0, np.nan).astype(np.float32)
                    dp_end = np.where(fin, dp_end, dp_calc)
                    fin = np.isfinite(dp_end)
                breadth_by_day[ds] = {
                    "up_ratio_pct": round(float(np.mean(dp_end[fin] > 0.0) * 100.0), 1) if fin.any() else 0.0,
                    "avg_dp_pct": round(float(np.mean(dp_end[fin])), 2) if fin.any() else 0.0,
                    "med_dp_pct": round(float(np.median(dp_end[fin])), 2) if fin.any() else 0.0,
                }
        return snaps_by_day, code_idx_by_day, breadth_by_day

    def _run_with_snapshots(
        self,
        *,
        all_days: Sequence[str],
        snaps_by_day: Dict[str, Dict[str, Any]],
        code_idx_by_day: Dict[str, Dict[str, int]],
        daily_cube: DailyHistoryCube,
        friction_pct: float = 0.15,
        hold_max_days: int = 3,
        slot_step: int = 1,
        strategy_mode: str = "baseline",
        exit_mode: str = "strict",
        regime_ms_out: Optional[List[float]] = None,
    ) -> Dict[str, Any]:
        from ats.fusion.market_tide import MINUTES

        t_start = time.perf_counter()
        s_mode = str(strategy_mode or "baseline").lower()
        use_pool = s_mode in ("pendulum_pool", "pendulum_pool_leader", "pendulum_pool_low_bias")
        pool = PendulumAnomalyPool()
        if use_pool and all_days:
            first_snap = snaps_by_day.get(all_days[0]) or {}
            pool.warm_seed_from_daily_cube(
                first_snap.get("codes") or (), all_days[0], daily_cube, lookback=3, max_pool_size=250,
            )

        trades: List[BacktestTradeRecord] = []
        frame_escape_ms: List[float] = []
        signal_days: List[str] = []
        pool_stats_by_day: Dict[str, Dict[str, int]] = {}
        cube_dates = list(daily_cube.dates)

        for di in range(len(all_days) - 1):
            ds = all_days[di]
            if use_pool and di > 0:
                prev_ds = all_days[di - 1]
                gap_dates = [d for d in cube_dates if prev_ds < d < ds]
                if gap_dates:
                    pool.advance_gap_days(gap_dates, daily_cube, max_age_days=5)

            signal_days.append(ds)
            snap = snaps_by_day[ds]
            codes = snap["codes"]
            names = snap.get("names") or ()
            sectors = snap.get("sectors") or ()
            n_stk = len(codes)
            latest = int(snap.get("latest", -1))
            if n_stk == 0 or latest < 10:
                continue

            daily_mat = daily_cube.slice_for_day(codes, ds)
            limit_pct = _limit_pct_array(codes, names)
            pool_masks = pool.get_pool_masks(codes) if use_pool else None

            px_mat = snap["prices"]
            vol_mat = snap.get("raw_vol")
            if vol_mat is None:
                vol_mat = snap["volumes"] if snap.get("volumes") is not None else np.zeros_like(px_mat)
            amt_mat = snap.get("raw_amt")
            if amt_mat is None:
                amt_mat = snap["amounts"] if snap.get("amounts") is not None else np.zeros_like(px_mat)
            vwap_mat = snap.get("vwap_today")
            rh_mat = snap.get("raw_high")
            rl_mat = snap.get("raw_low")
            vb_mat = snap["vwap_bias_stock"] if snap.get("vwap_bias_stock") is not None else np.zeros_like(px_mat)
            dp_mat = snap["day_pct_stock"] if snap.get("day_pct_stock") is not None else None
            anom_mat = snap["stock_anomaly"] if snap.get("stock_anomaly") is not None else np.zeros_like(px_mat)

            day_high = np.zeros(n_stk, dtype=np.float32)
            day_low = np.full(n_stk, np.inf, dtype=np.float32)
            am_low = np.full(n_stk, np.inf, dtype=np.float32)
            pm_low = np.full(n_stk, np.inf, dtype=np.float32)
            cum_vol = np.zeros(n_stk, dtype=np.float64)
            cum_amt = np.zeros(n_stk, dtype=np.float64)
            down_vol = np.zeros(n_stk, dtype=np.float64)
            valid_bars = np.zeros(n_stk, dtype=np.int32)
            abv_vw_bars = np.zeros(n_stk, dtype=np.int32)
            rej_state = np.zeros(n_stk, dtype=np.uint8)   # 0 ABOVE / 1 BELOW_ARM / 2 TOUCH
            below_arm = np.zeros(n_stk, dtype=np.uint8)
            reb_peak = np.zeros(n_stk, dtype=np.float32)
            vwap_reject_cnt = np.zeros(n_stk, dtype=np.int32)

            obv = np.zeros(n_stk, dtype=np.float64)
            obv_ring = np.zeros((30, n_stk), dtype=np.float64)
            obv_sum = np.zeros(n_stk, dtype=np.float64)
            obv_cnt = 0
            ring_pos = 0
            prev_px = np.zeros(n_stk, dtype=np.float32)
            vw_hist: List[np.ndarray] = []
            triggered = np.zeros(n_stk, dtype=bool)

            # 记录全天收盘前最后一次有效状态，供 PendulumAnomalyPool 盘后迭代
            day_esc_type = np.zeros(n_stk, dtype=np.uint8)
            day_esc_score = np.zeros(n_stk, dtype=np.float32)
            day_last_regime = np.zeros(n_stk, dtype=np.int8)
            day_last_vr = np.zeros(n_stk, dtype=np.float32)
            day_last_px = np.zeros(n_stk, dtype=np.float32)
            day_best_fs = np.zeros(n_stk, dtype=np.float32)

            for s in range(0, latest + 1):
                m_val = int(MINUTES[s]) if s < len(MINUTES) else 600
                hhmm_int = (m_val // 60) * 100 + (m_val % 60)

                p_s = np.asarray(px_mat[s], dtype=np.float32)
                fin = np.isfinite(p_s) & (p_s > 0.0)
                v_s = np.where(np.isfinite(vol_mat[s]) & (vol_mat[s] > 0.0), vol_mat[s], 0.0).astype(np.float64)
                a_s = np.where(np.isfinite(amt_mat[s]) & (amt_mat[s] > 0.0), amt_mat[s], 0.0).astype(np.float64)
                vb_s = np.where(np.isfinite(vb_mat[s]), vb_mat[s], 0.0).astype(np.float32)
                denom_vw = 1.0 + vb_s / 100.0
                vw_fallback = np.where(fin & (denom_vw > 0.1), p_s / np.maximum(denom_vw, 0.1), 0.0).astype(np.float32)
                if vwap_mat is not None:
                    vw_raw = np.asarray(vwap_mat[s], dtype=np.float32)
                    vw_s = np.where(np.isfinite(vw_raw) & (vw_raw > 0.0), vw_raw, vw_fallback).astype(np.float32)
                else:
                    vw_s = vw_fallback
                vw_hist.append(vw_s)

                if rh_mat is not None:
                    rh_s = np.asarray(rh_mat[s], dtype=np.float32)
                    hi_src = np.where(np.isfinite(rh_s) & (rh_s > 0.0), rh_s, p_s)
                    day_high = np.where(fin | (np.isfinite(rh_s) & (rh_s > 0.0)), np.maximum(day_high, hi_src), day_high)
                else:
                    day_high = np.where(fin, np.maximum(day_high, p_s), day_high)
                if rl_mat is not None:
                    rl_s = np.asarray(rl_mat[s], dtype=np.float32)
                    lo_src = np.where(np.isfinite(rl_s) & (rl_s > 0.0), rl_s, p_s)
                    has_lo = fin | (np.isfinite(rl_s) & (rl_s > 0.0))
                else:
                    lo_src = p_s
                    has_lo = fin
                day_low = np.where(has_lo, np.minimum(day_low, lo_src), day_low)
                if hhmm_int < 1300:
                    am_low = np.where(has_lo, np.minimum(am_low, lo_src), am_low)
                else:
                    pm_low = np.where(has_lo, np.minimum(pm_low, lo_src), pm_low)

                cum_vol += v_s
                cum_amt += np.where(a_s > 0.0, a_s, np.where(fin & (v_s > 0.0), p_s * v_s, 0.0))
                has_prev = fin & (prev_px > 0.0)
                down_vol += np.where(has_prev & (p_s < prev_px), v_s, 0.0)
                obv += np.where(has_prev & (p_s > prev_px), v_s, np.where(has_prev & (p_s < prev_px), -v_s, 0.0))
                prev_px = np.where(fin, p_s, prev_px)
                old_slot = obv_ring[ring_pos]
                obv_sum = obv_sum - old_slot + obv
                obv_ring[ring_pos] = obv
                ring_pos = (ring_pos + 1) % 30
                obv_cnt = min(30, obv_cnt + 1)
                maobv = obv_sum / max(1, obv_cnt)

                # 分时 VWAP 站上占比与反抽受阻计数
                vw_valid = fin & (vw_s > 0.0)
                valid_bars += vw_valid.astype(np.int32)
                abv_vw_bars += (vw_valid & (p_s >= vw_s * 0.999)).astype(np.int32)
                day_last_px = np.where(fin, p_s, day_last_px)

                below_vw = vw_valid & (p_s < vw_s * 0.9985)
                vw_prev = vw_hist[max(0, len(vw_hist) - 11)]
                with np.errstate(divide="ignore", invalid="ignore"):
                    vw_slope = np.where(vw_prev > 0.0, (vw_s - vw_prev) / vw_prev * 100.0, 0.0).astype(np.float32)

                st0 = vw_valid & (rej_state == 0)
                below_arm = np.where(st0 & below_vw, np.minimum(below_arm + 1, 10), np.where(st0, 0, below_arm)).astype(np.uint8)
                rej_state = np.where(st0 & (below_arm >= 2), 1, rej_state).astype(np.uint8)

                st1 = vw_valid & (rej_state == 1) & (p_s >= vw_s * 0.9975)
                rej_state = np.where(st1, 2, rej_state).astype(np.uint8)
                reb_peak = np.where(st1, p_s, reb_peak)

                st2 = vw_valid & (rej_state == 2)
                reclaim = st2 & (p_s >= vw_s * 1.0025)
                rej_state = np.where(reclaim, 0, rej_state).astype(np.uint8)
                below_arm = np.where(reclaim, 0, below_arm).astype(np.uint8)
                reb_peak = np.where(st2 & (~reclaim), np.maximum(reb_peak, p_s), reb_peak)
                hit_rej = st2 & (~reclaim) & ((vw_slope <= 0.02) | (obv < maobv)) & (p_s < reb_peak * 0.997) & below_vw
                vwap_reject_cnt += hit_rej.astype(np.int32)
                rej_state = np.where(hit_rej, 1, rej_state).astype(np.uint8)

                if hhmm_int < 1015 or hhmm_int > 1457 or (s % max(1, slot_step) != 0):
                    continue

                t0_esc = time.perf_counter()
                res = evaluate_pendulum_escape_slot_vec(
                    px=p_s,
                    day_high=day_high,
                    day_low=np.where(np.isfinite(day_low), day_low, 0.0),
                    vw=vw_s,
                    vw_prev=vw_prev,
                    cum_vol=cum_vol,
                    cum_amt=cum_amt,
                    obv=obv,
                    maobv=maobv,
                    hhmm_int=hhmm_int,
                    work_ratio=_work_time_ratio_from_hhmm(hhmm_int),
                    daily_mat=daily_mat,
                    limit_pct=limit_pct,
                    allow_intraday_strong=True,
                )
                frame_escape_ms.append((time.perf_counter() - t0_esc) * 1000.0)

                # 当日真实涨跌幅与大盘情绪（对 12-11/14/15 等 dp_mat 全 NaN 槽位用 daily_mat.prev_close 因果补算）
                with np.errstate(divide="ignore", invalid="ignore"):
                    dp_calc = np.where(
                        fin & (daily_mat.prev_close > 0.0),
                        (p_s / daily_mat.prev_close - 1.0) * 100.0,
                        np.nan,
                    ).astype(np.float32)
                if dp_mat is not None:
                    dp_raw = np.asarray(dp_mat[s], dtype=np.float32)
                    dp_s = np.where(np.isfinite(dp_raw), dp_raw, dp_calc).astype(np.float32)
                else:
                    dp_s = dp_calc
                fin_dp = fin & np.isfinite(dp_s)
                if np.any(fin_dp):
                    mkt_up_ratio = float(np.mean(dp_s[fin_dp] > 0.0) * 100.0)
                    mkt_med_dp = float(np.median(dp_s[fin_dp]))
                else:
                    mkt_up_ratio = 50.0
                    mkt_med_dp = 0.0

                abv_ratio = abv_vw_bars.astype(np.float32) / np.maximum(valid_bars, 1).astype(np.float32)
                dvs = (down_vol / np.maximum(cum_vol, 1.0)).astype(np.float32)
                t0_reg = time.perf_counter()
                reg_res = classify_intraday_regime_vec(
                    px=p_s,
                    vw=vw_s,
                    v3=res["v3"],
                    v5=res["v5"],
                    day_high=day_high,
                    day_low=np.where(np.isfinite(day_low), day_low, 0.0),
                    day_pct=dp_s,
                    mkt_med_pct=mkt_med_dp,
                    obv=obv,
                    maobv=maobv,
                    vw_slope_pct=vw_slope,
                    abv_vw_ratio=abv_ratio,
                    down_vol_share=dvs,
                    vwap_reject_cnt=vwap_reject_cnt,
                    am_low=np.where(np.isfinite(am_low), am_low, 0.0),
                    pm_low=np.where(np.isfinite(pm_low), pm_low, 0.0),
                    hhmm_int=hhmm_int,
                )
                if regime_ms_out is not None:
                    regime_ms_out.append((time.perf_counter() - t0_reg) * 1000.0)
                reg_arr = reg_res["regime"]
                rel_arr = reg_res["rel_strength"]

                # 记录日内累计逃逸状态（用于盘后迭代池）
                esc_hit_raw = res["escape_type"] > 0
                upd_esc = esc_hit_raw & (res["escape_score"] >= day_esc_score)
                day_esc_type = np.where(upd_esc, res["escape_type"], day_esc_type)
                day_esc_score = np.where(upd_esc, res["escape_score"], day_esc_score)
                day_last_regime = np.where(fin, reg_arr, day_last_regime)
                day_last_vr = np.where(fin, res["vol_ratio"], day_last_vr)

                # 按策略模式过滤候选入场信号
                cand = esc_hit_raw & (~triggered)
                if s_mode == "tail_focus":
                    cand &= ((hhmm_int >= 1330) | (res["escape_type"] == 1))
                elif s_mode == "market_gate":
                    cand &= ((hhmm_int >= 1330) | (res["escape_type"] == 1))
                elif s_mode in ("pendulum_pool", "pendulum_pool_leader", "pendulum_pool_low_bias"):
                    not_bd = reg_arr != REGIME_BREAKDOWN
                    max_dp = np.where(limit_pct >= 19.5, 6.5, 4.5)
                    max_reb = np.where(limit_pct >= 19.5, 8.0, 6.0)
                    dp_safe = np.nan_to_num(dp_s, nan=0.0)
                    anti_chase_pool = (
                        (dp_safe <= max_dp)
                        & (res["rebound_pct"] <= max_reb)
                        & (daily_mat.bias20_prev_pct <= 4.5)
                    )
                    path_a = (
                        pool_masks["in_pool"]
                        & (pool_masks["washout_days"] >= 1)
                        & (reg_arr == REGIME_ESCAPE_UP)
                        & ((hhmm_int >= 1330) | ((res["escape_type"] == 1) & (hhmm_int >= 1030)))
                        & (p_s >= np.where(pool_masks["ref_low"] > 0.0, pool_masks["ref_low"] * 0.995, 0.0))
                    )
                    path_b = (
                        ((res["escape_type"] == 1) | (res["escape_type"] == 3))
                        & (hhmm_int >= 1330)
                        & (res["rebound_pct"] >= 2.5)
                        & (res["close_pos"] >= 0.72)
                        & (reg_arr == REGIME_ESCAPE_UP)
                    )
                    cand &= not_bd & anti_chase_pool & (path_a | path_b)
                    if s_mode == "pendulum_pool_leader":
                        cand &= (rel_arr >= 1.5)
                    elif s_mode == "pendulum_pool_low_bias":
                        cand &= (daily_mat.bias20_prev_pct <= 0.0)

                hits = np.flatnonzero(cand)
                if len(hits) == 0:
                    continue

                best_fs, best_sec_idx = compute_best_sector_fs_at_slot(snap, s)
                day_best_fs = np.maximum(day_best_fs, best_fs)
                hm_str = f"{m_val // 60:02d}:{m_val % 60:02d}"
                for idx in hits.tolist():
                    fs_v = float(best_fs[idx])
                    rel_v = float(rel_arr[idx])
                    if s_mode == "market_gate":
                        if not (mkt_up_ratio >= 38.0 or (rel_v >= 3.0 and fs_v >= 60.0)):
                            continue
                    elif s_mode == "pendulum_pool_leader":
                        if not (mkt_up_ratio >= 35.0 or (rel_v >= 3.0 and fs_v >= 60.0)):
                            continue

                    triggered[idx] = True
                    c6 = codes[idx]
                    ep = float(p_s[idx])
                    si = int(best_sec_idx[idx])
                    sec_nm = str(sectors[si]) if (0 <= si < len(sectors)) else ""
                    et_str = ESCAPE_TYPE_LABELS.get(int(res["escape_type"][idx]), "UNKNOWN")
                    (
                        t1_op, t1_hi, t1_cl, t1_mae, t1_lu,
                        ex_d, ex_hm, ex_rule, g_pnl, n_pnl,
                    ) = _simulate_forward_wave_exit(
                        code=c6, entry_price=ep, entry_day_idx=di,
                        all_days=all_days, snaps_by_day=snaps_by_day,
                        code_idx_by_day=code_idx_by_day, daily_cube=daily_cube,
                        limit_pct_val=float(limit_pct[idx]), minutes_arr=MINUTES,
                        friction_pct=friction_pct, hold_max_days=hold_max_days,
                        exit_mode=exit_mode,
                    )
                    trades.append(BacktestTradeRecord(
                        signal_date=ds,
                        entry_hhmm=hm_str,
                        code=c6,
                        name=str(names[idx]) if idx < len(names) else c6,
                        escape_type=et_str,
                        score=round(float(res["escape_score"][idx]), 1),
                        entry_price=round(ep, 3),
                        sector_name=sec_nm,
                        sector_fs=round(fs_v, 1),
                        sector_fs_bucket=_sector_fs_bucket(fs_v),
                        time_bucket=_time_bucket(hhmm_int),
                        vol_ratio=round(float(res["vol_ratio"][idx]), 2),
                        rebound_pct=round(float(res["rebound_pct"][idx]), 2),
                        close_pos=round(float(res["close_pos"][idx]), 2),
                        tide_anomaly=round(float(anom_mat[s, idx]) if np.isfinite(anom_mat[s, idx]) else 0.0, 1),
                        t1_open_pct=t1_op,
                        t1_high_pct=t1_hi,
                        t1_close_pct=t1_cl,
                        t1_mae_pct=t1_mae,
                        t1_limit_up=t1_lu,
                        exit_date=ex_d,
                        exit_hhmm=ex_hm,
                        exit_rule=ex_rule,
                        gross_wave_pnl_pct=g_pnl,
                        net_wave_pnl_pct=n_pnl,
                    ))

            if use_pool:
                pool_stats_by_day[ds] = pool.update_day_end(
                    day=ds,
                    codes=codes,
                    regime=day_last_regime,
                    raw_escape_type=day_esc_type,
                    raw_escape_score=day_esc_score,
                    day_low=np.where(np.isfinite(day_low), day_low, 0.0),
                    day_close=day_last_px,
                    vol_ratio=day_last_vr,
                    ma_spread_pct=daily_mat.ma_spread_pct,
                    entry_gate_ok=daily_mat.entry_gate_ok,
                    sector_fs=day_best_fs,
                    max_age_days=5,
                )

        # 汇总多维交叉统计表
        overall = _aggregate_group(trades)
        overall["signal_days"] = len(signal_days)
        overall["avg_per_day"] = round(len(trades) / max(1, len(signal_days)), 1)
        overall["avg_frame_escape_ms"] = round(float(np.mean(frame_escape_ms)), 3) if frame_escape_ms else 0.0
        overall["p95_frame_escape_ms"] = round(float(np.percentile(frame_escape_ms, 95)), 3) if frame_escape_ms else 0.0
        overall["elapsed_sec"] = round(time.perf_counter() - t_start, 2)

        def _group_by(key_fn: Callable[[BacktestTradeRecord], str]) -> Dict[str, Dict[str, Any]]:
            buckets: Dict[str, List[BacktestTradeRecord]] = collections.defaultdict(list)
            for t in trades:
                buckets[key_fn(t)].append(t)
            return {k: _aggregate_group(buckets[k]) for k in sorted(buckets.keys())}

        by_escape_type = _group_by(lambda t: t.escape_type)
        by_sector_fs = _group_by(lambda t: t.sector_fs_bucket)
        by_time_bucket = _group_by(lambda t: t.time_bucket)
        by_score_bucket = _group_by(
            lambda t: "高分(score>=85)" if t.score >= 85.0 else ("中分(75~85)" if t.score >= 75.0 else "基础(<75)")
        )
        by_day = _group_by(lambda t: t.signal_date)
        by_combo_raw = _group_by(lambda t: f"{t.escape_type} | {t.sector_fs_bucket} | {t.time_bucket}")
        by_combo = dict(sorted(
            ((k, v) for k, v in by_combo_raw.items() if v["count"] >= 5),
            key=lambda kv: (kv[1]["avg_net_pnl_pct"], kv[1]["profit_factor"]),
            reverse=True,
        ))
        candidate_filters: Dict[str, Dict[str, Any]] = {
            "全市场基线": overall,
            "尾盘(>=14:00)": _aggregate_group([t for t in trades if t.time_bucket.startswith("尾盘")]),
            "强主线(fs>=65)": _aggregate_group([t for t in trades if t.sector_fs >= 65.0]),
            "高分(>=80)": _aggregate_group([t for t in trades if t.score >= 80.0]),
            "尾盘+强主线(fs>=65)": _aggregate_group([t for t in trades if t.time_bucket.startswith("尾盘") and t.sector_fs >= 65.0]),
            "E1黄金坑全集": _aggregate_group([t for t in trades if t.escape_type == "E1_SHAKEOUT"]),
            "E1+强主线(fs>=65)": _aggregate_group([t for t in trades if t.escape_type == "E1_SHAKEOUT" and t.sector_fs >= 65.0]),
            "E3低位反包": _aggregate_group([t for t in trades if t.escape_type == "E3_BOTTOM_SNAP"]),
        }

        sorted_pnl = sorted(trades, key=lambda t: t.net_wave_pnl_pct, reverse=True)
        notable = [asdict(t) for t in trades if t.code in ("002645", "002384", "002129", "300619", "600150", "688525")]
        return {
            "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "strategy_mode": strategy_mode,
            "exit_mode": exit_mode,
            "all_days": list(all_days),
            "signal_days": signal_days,
            "daily_source": daily_cube.source,
            "friction_pct": friction_pct,
            "hold_max_days": hold_max_days,
            "overall": overall,
            "pool_stats_by_day": pool_stats_by_day,
            "by_escape_type": by_escape_type,
            "by_sector_fs": by_sector_fs,
            "by_time_bucket": by_time_bucket,
            "by_score_bucket": by_score_bucket,
            "by_day": by_day,
            "by_combo": by_combo,
            "candidate_filters": candidate_filters,
            "top_winners": [asdict(t) for t in sorted_pnl[:10]],
            "top_losers": [asdict(t) for t in sorted_pnl[-10:]],
            "notable_cases": notable,
        }

    def run(
        self,
        cache: Dict[str, Any],
        daily_cube: DailyHistoryCube,
        *,
        days: Optional[Sequence[str]] = None,
        ind_map: Optional[Dict[str, str]] = None,
        friction_pct: float = 0.15,
        hold_max_days: int = 3,
        slot_step: int = 1,
        strategy_mode: str = "baseline",
        exit_mode: str = "strict",
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        all_days = list(days) if days else discover_cache_days(cache)
        if len(all_days) < 2:
            raise ValueError(f"至少需要 2 个完整交易日才能执行滚动回测，当前发现: {all_days}")
        snaps_by_day, code_idx_by_day, breadth_by_day = self._build_day_snapshots(
            cache, daily_cube, all_days, ind_map=ind_map, progress_cb=progress_cb,
        )
        res = self._run_with_snapshots(
            all_days=all_days,
            snaps_by_day=snaps_by_day,
            code_idx_by_day=code_idx_by_day,
            daily_cube=daily_cube,
            friction_pct=friction_pct,
            hold_max_days=hold_max_days,
            slot_step=slot_step,
            strategy_mode=strategy_mode,
            exit_mode=exit_mode,
        )
        res["breadth_by_day"] = breadth_by_day
        return res

    def run_ablation_suite(
        self,
        cache: Dict[str, Any],
        daily_cube: DailyHistoryCube,
        *,
        days: Optional[Sequence[str]] = None,
        ind_map: Optional[Dict[str, str]] = None,
        friction_pct: float = 0.15,
        hold_max_days: int = 3,
        slot_step: int = 1,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """构建一次全市场潮汐快照，快速并行对比 7 组策略消融方案。"""
        t0 = time.perf_counter()
        all_days = list(days) if days else discover_cache_days(cache)
        if len(all_days) < 2:
            raise ValueError(f"至少需要 2 个完整交易日才能执行滚动回测，当前发现: {all_days}")
        snaps_by_day, code_idx_by_day, breadth_by_day = self._build_day_snapshots(
            cache, daily_cube, all_days, ind_map=ind_map, progress_cb=progress_cb,
        )

        configs = [
            ("V0_BASELINE", "baseline", "strict"),
            ("V1_TAIL_FOCUS", "tail_focus", "strict"),
            ("V2_POOL_STRICT", "pendulum_pool", "strict"),
            ("V3_POOL_SURGE_LOCK", "pendulum_pool", "t1_surge_lock"),
            ("V4_POOL_STRONG_STAY", "pendulum_pool", "strong_stay"),
            ("V5_POOL_LEADER_LOCK", "pendulum_pool_leader", "t1_surge_lock"),
            ("V6_LOW_BIAS_POOL_LOCK", "pendulum_pool_low_bias", "t1_surge_lock"),
        ]
        # 计算每个信号日对应的次日等权市场均值，用于衡量相对大盘超额 alpha
        mkt_next_map: Dict[str, float] = {}
        for di in range(len(all_days) - 1):
            ds = all_days[di]
            nxt = all_days[di + 1]
            bd_nxt = breadth_by_day.get(nxt) or {}
            mkt_next_map[ds] = float(bd_nxt.get("avg_dp_pct", 0.0))

        results: Dict[str, Dict[str, Any]] = {}
        regime_ms: List[float] = []
        summary_table: Dict[str, Dict[str, Any]] = {}

        for label, s_mode, e_mode in configs:
            if progress_cb:
                progress_cb(f"运行消融方案 {label} ({s_mode} / {e_mode})...")
            res = self._run_with_snapshots(
                all_days=all_days,
                snaps_by_day=snaps_by_day,
                code_idx_by_day=code_idx_by_day,
                daily_cube=daily_cube,
                friction_pct=friction_pct,
                hold_max_days=hold_max_days,
                slot_step=slot_step,
                strategy_mode=s_mode,
                exit_mode=e_mode,
                regime_ms_out=regime_ms,
            )
            results[label] = res
            # 样本加权次日大盘均涨跌 -> 计算相对大盘超额 alpha
            by_d = res.get("by_day") or {}
            tot_n = sum(v["count"] for v in by_d.values())
            if tot_n > 0:
                mkt_bench = sum(v["count"] * mkt_next_map.get(d, 0.0) for d, v in by_d.items()) / tot_n
            else:
                mkt_bench = 0.0
            alpha_pct = round(res["overall"]["avg_net_pnl_pct"] - mkt_bench, 3)
            summary_table[label] = {
                **res["overall"],
                "strategy_mode": s_mode,
                "exit_mode": e_mode,
                "mkt_bench_pct": round(mkt_bench, 3),
                "alpha_vs_mkt_pct": alpha_pct,
            }

        # 选出最优方案（优先样本 >= 10，按 profit_factor -> avg_net_pnl_pct）
        eligible = [(k, v) for k, v in summary_table.items() if v["count"] >= 10] or list(summary_table.items())
        best_label = max(eligible, key=lambda kv: (kv[1]["profit_factor"], kv[1]["avg_net_pnl_pct"]))[0]
        return {
            "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "all_days": all_days,
            "signal_days": all_days[:-1],
            "daily_source": daily_cube.source,
            "friction_pct": friction_pct,
            "hold_max_days": hold_max_days,
            "breadth_by_day": breadth_by_day,
            "avg_frame_regime_ms": round(float(np.mean(regime_ms)), 3) if regime_ms else 0.0,
            "p95_frame_regime_ms": round(float(np.percentile(regime_ms, 95)), 3) if regime_ms else 0.0,
            "total_elapsed_sec": round(time.perf_counter() - t0, 2),
            "summary_table": summary_table,
            "best_label": best_label,
            "variants": results,
        }

    @staticmethod
    def export_ablation_report(ablation_res: Dict[str, Any], out_dir: Optional[str | Path] = None) -> Tuple[Path, Path]:
        if out_dir is None:
            try:
                from sys_utils import get_app_root
                base = Path(get_app_root()) / "logs" / "signal_tracking" / "reports"
            except Exception:
                base = Path.cwd() / "logs" / "signal_tracking" / "reports"
        else:
            base = Path(out_dir)
        base.mkdir(parents=True, exist_ok=True)
        last_d = (ablation_res.get("signal_days") or ["latest"])[-1]
        json_p = base / f"tide_pendulum_ablation_{last_d}.json"
        md_p = base / f"tide_pendulum_ablation_{last_d}.md"

        tmp_j = json_p.with_suffix(".json.tmp")
        tmp_j.write_text(json.dumps(ablation_res, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp_j), str(json_p))

        best_label = ablation_res.get("best_label", "")
        best_res = (ablation_res.get("variants") or {}).get(best_label) or {}
        lines = [
            f"# 全市场多日滚动「异动池迭代钟摆逃逸」消融对比报告 ({ablation_res.get('generated_at', '')})",
            "",
            f"- 覆盖交易日：`{ablation_res.get('all_days', [])}`（信号日：`{ablation_res.get('signal_days', [])}`）",
            f"- 日线源：`{ablation_res.get('daily_source', '')}` | 摩擦成本：`{ablation_res.get('friction_pct', 0.15)}%` | 最大持有：`T+{ablation_res.get('hold_max_days', 3)}`",
            f"- **最优方案**：`{best_label}` | **分时方向单帧耗时**：avg `{ablation_res.get('avg_frame_regime_ms', 0):.3f}ms` / p95 `{ablation_res.get('p95_frame_regime_ms', 0):.3f}ms` | 总耗时 `{ablation_res.get('total_elapsed_sec', 0):.2f}s`",
            "",
            "## 1. 每日全市场涨跌宽度（锚点补齐验证）",
            "| 交易日 | 上涨家数占比% | 全市场均涨跌% | 中位数涨跌% |",
            "|---|---:|---:|---:|",
        ]
        for ds, bd in (ablation_res.get("breadth_by_day") or {}).items():
            lines.append(f"| {ds} | {bd['up_ratio_pct']:.1f} | {bd['avg_dp_pct']:+.2f} | {bd['med_dp_pct']:+.2f} |")
        lines.append("")

        lines.append("## 2. 7 组策略消融并排对比")
        lines.append("| 方案 | 策略/退出 | 样本 | 日均 | 胜率% | 盈亏比 | 扣费均盈% | 超额% | 均赢% | 均亏% | T1开% | T1高% | 涨停% |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for label, v in (ablation_res.get("summary_table") or {}).items():
            mark = " **" if label == best_label else ""
            end_m = "**" if label == best_label else ""
            lines.append(
                f"|{mark} {label}{end_m} | {v['strategy_mode']}/{v['exit_mode']} | {v['count']} | {v['avg_per_day']:.1f} | "
                f"{v['win_rate_pct']:.1f} | {v['profit_factor']:.2f} | {v['avg_net_pnl_pct']:+.3f} | "
                f"{v.get('alpha_vs_mkt_pct', 0.0):+.3f} | {v['avg_win_pct']:+.2f} | {v['avg_loss_pct']:+.2f} | "
                f"{v['avg_t1_open_pct']:+.2f} | {v['avg_t1_high_pct']:+.2f} | {v['t1_limit_up_rate']:.1f} |"
            )
        lines.append("")

        def _md_table(title: str, tbl: Dict[str, Dict[str, Any]]) -> None:
            lines.append(f"## {title}")
            lines.append("| 分组 | 样本 | 胜率% | 盈亏比 | 扣费均盈% | 均赢% | 均亏% | T1开% | T1高% | T1>=3% | 涨停% |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
            for k, v in tbl.items():
                lines.append(
                    f"| {k} | {v['count']} | {v['win_rate_pct']:.1f} | {v['profit_factor']:.2f} | "
                    f"{v['avg_net_pnl_pct']:+.3f} | {v['avg_win_pct']:+.2f} | {v['avg_loss_pct']:+.2f} | "
                    f"{v['avg_t1_open_pct']:+.2f} | {v['avg_t1_high_pct']:+.2f} | {v['t1_hit_3pct_rate']:.1f} | {v['t1_limit_up_rate']:.1f} |"
                )
            lines.append("")

        if best_res:
            _md_table(f"3. 最优方案 `{best_label}` 按日稳定性", best_res.get("by_day") or {})
            _md_table(f"4. 最优方案 `{best_label}` 按逃逸原型", best_res.get("by_escape_type") or {})
            _md_table(f"5. 最优方案 `{best_label}` 按潮汐板块强度", best_res.get("by_sector_fs") or {})
            notable = best_res.get("notable_cases") or []
            if notable:
                lines.append(f"## 6. 最优方案 `{best_label}` 重点标杆股")
                lines.append("| 信号日 | 时间 | 代码 | 名称 | 原型 | 评分 | 板块 | fs | T1高% | 扣费净盈% | 退出规则 |")
                lines.append("|---|---|---|---|---|---:|---|---:|---:|---:|---|")
                for t in notable:
                    lines.append(
                        f"| {t['signal_date']} | {t['entry_hhmm']} | {t['code']} | {t['name']} | {t['escape_type']} | "
                        f"{t['score']:.0f} | {t['sector_name']} | {t['sector_fs']:.0f} | {t['t1_high_pct']:+.2f} | "
                        f"{t['net_wave_pnl_pct']:+.2f} | {t['exit_rule']} |"
                    )
                lines.append("")

        tmp_m = md_p.with_suffix(".md.tmp")
        tmp_m.write_text("\n".join(lines), encoding="utf-8")
        os.replace(str(tmp_m), str(md_p))
        return md_p, json_p

    @staticmethod
    def export_report(result: Dict[str, Any], out_dir: Optional[str | Path] = None) -> Tuple[Path, Path]:
        if out_dir is None:
            try:
                from sys_utils import get_app_root
                base = Path(get_app_root()) / "logs" / "signal_tracking" / "reports"
            except Exception:
                base = Path.cwd() / "logs" / "signal_tracking" / "reports"
        else:
            base = Path(out_dir)
        base.mkdir(parents=True, exist_ok=True)
        last_d = (result.get("signal_days") or ["latest"])[-1]
        json_p = base / f"tide_pendulum_backtest_{last_d}.json"
        md_p = base / f"tide_pendulum_backtest_{last_d}.md"

        tmp_j = json_p.with_suffix(".json.tmp")
        tmp_j.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp_j), str(json_p))

        ov = result.get("overall") or {}
        lines = [
            f"# 全市场多日滚动「潮汐 + 钟摆逃逸 VWAP」因果回测报告 ({result.get('generated_at', '')})",
            "",
            f"- 覆盖交易日：`{result.get('all_days', [])}`（信号日：`{result.get('signal_days', [])}`）",
            f"- 日线源：`{result.get('daily_source', '')}`",
            f"- 摩擦成本：`{result.get('friction_pct', 0.15)}%`（双边） | 最大持有：`T+{result.get('hold_max_days', 3)}`",
            f"- **总成交笔数**：`{ov.get('count', 0)}`（日均 `{ov.get('avg_per_day', 0)}` 只） | **胜率**：`{ov.get('win_rate_pct', 0):.1f}%` | **盈亏比 (PF)**：`{ov.get('profit_factor', 0):.2f}` | **扣费均盈**：`{ov.get('avg_net_pnl_pct', 0):+.3f}%`",
            f"- **T+1 开盘溢价均**：`{ov.get('avg_t1_open_pct', 0):+.2f}%` | **T+1 最高冲高均**：`{ov.get('avg_t1_high_pct', 0):+.2f}%`（`>=3%`: `{ov.get('t1_hit_3pct_rate', 0):.1f}%`, `>=5%`: `{ov.get('t1_hit_5pct_rate', 0):.1f}%`, 涨停: `{ov.get('t1_limit_up_rate', 0):.1f}%`）",
            f"- **单帧向量化逃逸耗时**：avg `{ov.get('avg_frame_escape_ms', 0):.3f}ms` / p95 `{ov.get('p95_frame_escape_ms', 0):.3f}ms` | 总耗时 `{ov.get('elapsed_sec', 0):.2f}s`",
            "",
        ]

        def _md_table(title: str, tbl: Dict[str, Dict[str, Any]]) -> None:
            lines.append(f"## {title}")
            lines.append("| 分组 | 样本 | 胜率% | 盈亏比 | 扣费均盈% | 均赢% | 均亏% | T1开% | T1高% | T1>=3% | 涨停% |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
            for k, v in tbl.items():
                lines.append(
                    f"| {k} | {v['count']} | {v['win_rate_pct']:.1f} | {v['profit_factor']:.2f} | "
                    f"{v['avg_net_pnl_pct']:+.3f} | {v['avg_win_pct']:+.2f} | {v['avg_loss_pct']:+.2f} | "
                    f"{v['avg_t1_open_pct']:+.2f} | {v['avg_t1_high_pct']:+.2f} | {v['t1_hit_3pct_rate']:.1f} | {v['t1_limit_up_rate']:.1f} |"
                )
            lines.append("")

        _md_table("1. 按逃逸原型统计", result.get("by_escape_type") or {})
        _md_table("2. 按潮汐板块强度统计", result.get("by_sector_fs") or {})
        _md_table("3. 按触发时段统计", result.get("by_time_bucket") or {})
        _md_table("4. 按信号交易日稳定性", result.get("by_day") or {})
        _md_table("5. 三维交叉组合 Top (样本>=5)", result.get("by_combo") or {})
        _md_table("6. Stage 3 候选过滤门控对比", result.get("candidate_filters") or {})

        notable = result.get("notable_cases") or []
        if notable:
            lines.append("## 7. 重点关注标杆股命中记录")
            lines.append("| 信号日 | 时间 | 代码 | 名称 | 原型 | 评分 | 板块 | fs | T1高% | 扣费净盈% | 退出规则 |")
            lines.append("|---|---|---|---|---|---:|---|---:|---:|---:|---|")
            for t in notable:
                lines.append(
                    f"| {t['signal_date']} | {t['entry_hhmm']} | {t['code']} | {t['name']} | {t['escape_type']} | "
                    f"{t['score']:.0f} | {t['sector_name']} | {t['sector_fs']:.0f} | {t['t1_high_pct']:+.2f} | "
                    f"{t['net_wave_pnl_pct']:+.2f} | {t['exit_rule']} |"
                )
            lines.append("")

        tmp_m = md_p.with_suffix(".md.tmp")
        tmp_m.write_text("\n".join(lines), encoding="utf-8")
        os.replace(str(tmp_m), str(md_p))
        return md_p, json_p
