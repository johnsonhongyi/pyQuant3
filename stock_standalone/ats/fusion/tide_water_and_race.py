# -*- coding: utf-8 -*-
"""
ats/fusion/tide_water_and_race.py
---------------------------------
全市场水量（成交量能水位/U型标准化虚量比/15m进水加速度/吸水集中度）、
5 态潮汐波次分类、紧凑题材纯度归因（宽基降权）与双层横向赛马参照系。

设计红线：
1. 纯 NumPy 向量化、严格因果（仅使用 `< D_k` 5日均量与 `<= s` 分钟累计量额）；
2. 零盘中磁盘/网络 IO，5,580 股单帧合并耗时目标 `< 2.0ms`；
3. 可同时复用于离线滚动回测引擎与实时 `TideDay` / `CatcherAlignmentEngine`。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

TIDE_WAVE_FLOOD_STRONG = "FLOOD_STRONG"
TIDE_WAVE_DRY_FLOOD = "DRY_FLOOD"
TIDE_WAVE_PANIC_EBB = "PANIC_EBB"
TIDE_WAVE_DRY_EBB_TAIL = "DRY_EBB_TAIL"
TIDE_WAVE_CHOP = "CHOP_ROTATION"

TIDE_WAVE_LABELS: Dict[str, str] = {
    TIDE_WAVE_FLOOD_STRONG: "🌊放水涨潮",
    TIDE_WAVE_DRY_FLOOD: "☁️缩量虚涨",
    TIDE_WAVE_PANIC_EBB: "🔻放水退潮",
    TIDE_WAVE_DRY_EBB_TAIL: "🌤️缩量退潮尾声",
    TIDE_WAVE_CHOP: "〰️震荡轮动",
}

WAVE_PHASE_TO_INT: Dict[str, int] = {
    TIDE_WAVE_CHOP: 0,
    TIDE_WAVE_DRY_EBB_TAIL: 1,
    TIDE_WAVE_PANIC_EBB: 2,
    TIDE_WAVE_DRY_FLOOD: 3,
    TIDE_WAVE_FLOOD_STRONG: 4,
}

INT_TO_WAVE_PHASE: Dict[int, str] = {v: k for k, v in WAVE_PHASE_TO_INT.items()}

WAVE_SHORT_LABELS: Dict[int, str] = {
    0: "震荡轮动",
    1: "缩量退潮",
    2: "放水退潮",
    3: "缩量虚涨",
    4: "放水涨潮",
}

BROAD_UMBRELLA_KEYWORDS: Tuple[str, ...] = (
    "深股通", "沪股通", "融资融券", "转融券", "富时罗素", "标普道琼斯", "MSCI",
    "证金", "汇金", "央企", "国企", "行业龙头", "百元股", "高价股", "低价股",
    "中字头", "出海50", "同花顺",
)

# A 股经验 U 型累计成交量分时曲线 (trading_minutes_elapsed, cum_fraction)
_U_CURVE_POINTS: Tuple[Tuple[float, float], ...] = (
    (0.0, 0.02),     # 09:30
    (15.0, 0.16),    # 09:45
    (30.0, 0.25),    # 10:00
    (60.0, 0.37),    # 10:30
    (90.0, 0.47),    # 11:00
    (120.0, 0.56),   # 11:30
    (150.0, 0.65),   # 13:30
    (180.0, 0.74),   # 14:00
    (210.0, 0.84),   # 14:30
    (225.0, 0.91),   # 14:45
    (240.0, 1.00),   # 15:00
)
_U_X = np.array([p[0] for p in _U_CURVE_POINTS], dtype=np.float64)
_U_Y = np.array([p[1] for p in _U_CURVE_POINTS], dtype=np.float64)


def intraday_cum_vol_fraction(hhmm_int: int) -> float:
    """按 A 股经验 U 型量能曲线估算当前时刻累计成交量占全天的比例 (0.04..1.00)。"""
    hh = int(hhmm_int) // 100
    mm = int(hhmm_int) % 100
    mins = hh * 60 + mm
    if mins <= 9 * 60 + 30:
        elapsed = 0.0
    elif mins <= 11 * 60 + 30:
        elapsed = float(mins - (9 * 60 + 30))
    elif mins < 13 * 60:
        elapsed = 120.0
    elif mins <= 15 * 60:
        elapsed = 120.0 + float(mins - 13 * 60)
    else:
        elapsed = 240.0
    return float(max(0.04, min(1.0, float(np.interp(elapsed, _U_X, _U_Y)))))


@dataclass
class MarketWaterSnapshot:
    hhmm_int: int
    wave_phase: str
    wave_label: str
    mkt_up_ratio: float
    mkt_avg_dp: float
    mkt_med_dp: float
    mkt_cum_vol: float
    mkt_cum_amt: float
    mkt_avg_vol_5d: float
    mkt_water_vr: float
    mkt_water_norm_vr: float
    mkt_vol_15m: float
    mkt_water_accel: float
    stock_water_share_bps: np.ndarray
    stock_water_conc: np.ndarray


def compute_market_water_slot(
    *,
    cum_vol: np.ndarray,
    cum_amt: np.ndarray,
    vol_15m: np.ndarray,
    mkt_vol_15m_prev: float,
    avg_vol_5d: np.ndarray,
    dp_s: np.ndarray,
    valid_mask: np.ndarray,
    hhmm_int: int,
    work_ratio: float,
) -> MarketWaterSnapshot:
    """
    计算严格因果的当前分钟槽全市场水量与 5 态潮汐波次。
    所有基线（avg_vol_5d）均来自 `< D_k`，累计量（cum_vol / vol_15m）均来自 `<= s`。
    """
    n = len(cum_vol)
    valid = np.asarray(valid_mask, dtype=bool)
    dp_f = np.asarray(dp_s, dtype=np.float32)
    fin_dp = valid & np.isfinite(dp_f)
    if np.any(fin_dp):
        dp_vals = dp_f[fin_dp]
        mkt_up_ratio = float(np.mean(dp_vals > 0.0) * 100.0)
        mkt_avg_dp = float(np.mean(dp_vals))
        mkt_med_dp = float(np.median(dp_vals))
    else:
        mkt_up_ratio = 50.0
        mkt_avg_dp = 0.0
        mkt_med_dp = 0.0

    cv_f = np.where(np.isfinite(cum_vol) & (cum_vol > 0.0), cum_vol, 0.0).astype(np.float64)
    ca_f = np.where(np.isfinite(cum_amt) & (cum_amt > 0.0), cum_amt, 0.0).astype(np.float64)
    v15_f = np.where(np.isfinite(vol_15m) & (vol_15m > 0.0), vol_15m, 0.0).astype(np.float64)
    av5_f = np.where(np.isfinite(avg_vol_5d) & (avg_vol_5d > 0.0), avg_vol_5d, 0.0).astype(np.float64)

    mkt_cum_vol = float(np.sum(cv_f))
    mkt_cum_amt = float(np.sum(ca_f))
    mkt_avg_vol_5d = float(np.sum(av5_f))
    mkt_vol_15m = float(np.sum(v15_f))

    wr = max(0.05, float(work_ratio))
    u_frac = max(0.04, intraday_cum_vol_fraction(hhmm_int))
    if mkt_avg_vol_5d > 0.0:
        mkt_water_vr = (mkt_cum_vol / wr) / mkt_avg_vol_5d
        mkt_water_norm_vr = (mkt_cum_vol / u_frac) / mkt_avg_vol_5d
    else:
        mkt_water_vr = 1.0
        mkt_water_norm_vr = 1.0

    prev_15 = float(mkt_vol_15m_prev)
    if prev_15 > 0.0:
        mkt_water_accel = float(np.clip(mkt_vol_15m / prev_15 - 1.0, -1.0, 3.0))
    else:
        mkt_water_accel = 0.0

    if n == 0 or mkt_vol_15m <= 0.0:
        share_bps = np.zeros(n, dtype=np.float32)
        conc = np.zeros(n, dtype=np.float32)
    else:
        share_bps = ((v15_f / mkt_vol_15m) * 10000.0).astype(np.float32)
        if mkt_avg_vol_5d > 0.0:
            base_bps = (av5_f / mkt_avg_vol_5d) * 10000.0
            with np.errstate(divide="ignore", invalid="ignore"):
                conc_raw = np.where(base_bps > 1e-4, share_bps / np.maximum(base_bps, 1e-4), 0.0)
            conc = np.clip(conc_raw, 0.0, 20.0).astype(np.float32)
        else:
            conc = np.zeros(n, dtype=np.float32)

    if mkt_up_ratio >= 55.0 and mkt_water_norm_vr >= 1.0:
        phase = TIDE_WAVE_FLOOD_STRONG
    elif mkt_up_ratio >= 55.0 and mkt_water_norm_vr < 1.0:
        phase = TIDE_WAVE_DRY_FLOOD
    elif mkt_up_ratio < 35.0 and mkt_water_norm_vr >= 1.0:
        phase = TIDE_WAVE_PANIC_EBB
    elif mkt_up_ratio < 42.0 and (mkt_water_norm_vr < 1.0 or mkt_water_accel < -0.05):
        phase = TIDE_WAVE_DRY_EBB_TAIL
    else:
        phase = TIDE_WAVE_CHOP

    return MarketWaterSnapshot(
        hhmm_int=int(hhmm_int),
        wave_phase=phase,
        wave_label=TIDE_WAVE_LABELS[phase],
        mkt_up_ratio=round(mkt_up_ratio, 2),
        mkt_avg_dp=round(mkt_avg_dp, 3),
        mkt_med_dp=round(mkt_med_dp, 3),
        mkt_cum_vol=mkt_cum_vol,
        mkt_cum_amt=mkt_cum_amt,
        mkt_avg_vol_5d=mkt_avg_vol_5d,
        mkt_water_vr=round(mkt_water_vr, 3),
        mkt_water_norm_vr=round(mkt_water_norm_vr, 3),
        mkt_vol_15m=mkt_vol_15m,
        mkt_water_accel=round(mkt_water_accel, 3),
        stock_water_share_bps=share_bps,
        stock_water_conc=conc,
    )


def _percentile_rank_vec(vals: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """纯 NumPy 计算横截面秩百分位 (0..100)，无 Python 循环。"""
    n = len(vals)
    out = np.zeros(n, dtype=np.float32)
    mask = np.asarray(valid, dtype=bool) & np.isfinite(vals)
    cnt = int(np.sum(mask))
    if cnt < 2:
        return out
    sub = np.asarray(vals[mask], dtype=np.float64)
    order = np.argsort(sub, kind="mergesort")
    ranks = np.empty(cnt, dtype=np.float32)
    ranks[order] = np.linspace(0.0, 100.0, cnt, dtype=np.float32)
    out[mask] = ranks
    return out


def compute_compact_sector_attribution_slot(
    snap: Dict[str, Any],
    slot: int,
    *,
    stock_water_conc: np.ndarray,
    stock_dp: np.ndarray,
    stock_vb: np.ndarray,
) -> Dict[str, Any]:
    """
    紧凑题材纯度归因（宽基概念降权）：
    - 按活跃共振占比 `active_peers / size` + 板块 15m 吸水集中度 `sec_water_conc` 评分；
    - 对宽基/umbrella 概念（`size > 120` 或命中宽基词）施加显著规模惩罚；
    - 返回板块级指标及每只股票的 `best_compact_fs` / `best_compact_sec_idx`。
    """
    codes = snap.get("codes") or ()
    sectors = snap.get("sectors") or ()
    n_stk = len(codes)
    n_sec = len(sectors)
    if n_stk == 0 or n_sec == 0:
        return {
            "sec_compact_fs": np.zeros(n_sec, dtype=np.float32),
            "sec_purity_ratio": np.zeros(n_sec, dtype=np.float32),
            "sec_water_conc": np.zeros(n_sec, dtype=np.float32),
            "sec_active_peers": np.zeros(n_sec, dtype=np.int32),
            "sec_vb": np.zeros(n_sec, dtype=np.float32),
            "sec_rank_vb_pct": np.zeros(n_sec, dtype=np.float32),
            "best_compact_fs": np.zeros(n_stk, dtype=np.float32),
            "best_compact_sec_idx": np.full(n_stk, -1, dtype=np.int32),
        }

    dp_f = np.nan_to_num(np.asarray(stock_dp, dtype=np.float32), nan=0.0)
    vb_f = np.nan_to_num(np.asarray(stock_vb, dtype=np.float32), nan=0.0)
    wc_f = np.nan_to_num(np.asarray(stock_water_conc, dtype=np.float32), nan=0.0)
    active_stk = ((dp_f >= 1.5) & (vb_f >= 0.0)).astype(np.float32)

    sizes = np.zeros(n_sec, dtype=np.float32)
    active_peers = np.zeros(n_sec, dtype=np.float32)
    wc_sum = np.zeros(n_sec, dtype=np.float32)
    vb_sum = np.zeros(n_sec, dtype=np.float32)
    vb_cnt = np.zeros(n_sec, dtype=np.float32)

    stk_ids = snap.get("stock_ids")
    sec_ids = snap.get("sector_ids")
    use_edges = (stk_ids is not None and sec_ids is not None and len(stk_ids) == len(sec_ids) and len(stk_ids) > 0)
    if use_edges:
        s_i = np.asarray(stk_ids, dtype=np.int32)
        g_i = np.asarray(sec_ids, dtype=np.int32)
        sizes = np.bincount(g_i, minlength=n_sec).astype(np.float32)
        active_peers = np.bincount(g_i, weights=active_stk[s_i], minlength=n_sec).astype(np.float32)
        wc_sum = np.bincount(g_i, weights=wc_f[s_i], minlength=n_sec).astype(np.float32)
        vb_fin = np.isfinite(stock_vb[s_i]).astype(np.float32)
        vb_sum = np.bincount(g_i, weights=vb_f[s_i] * vb_fin, minlength=n_sec).astype(np.float32)
        vb_cnt = np.bincount(g_i, weights=vb_fin, minlength=n_sec).astype(np.float32)
    else:
        for gi, grp in enumerate(snap.get("groups") or ()):
            if not len(grp):
                continue
            ga = np.asarray(grp, dtype=np.int32)
            sizes[gi] = float(len(ga))
            active_peers[gi] = float(np.sum(active_stk[ga]))
            wc_sum[gi] = float(np.sum(wc_f[ga]))
            vf = np.isfinite(stock_vb[ga])
            vb_cnt[gi] = float(np.sum(vf))
            if np.any(vf):
                vb_sum[gi] = float(np.sum(vb_f[ga[vf]]))

    safe_sizes = np.maximum(sizes, 1.0)
    purity_ratio = np.where(sizes > 0.0, active_peers / safe_sizes, 0.0).astype(np.float32)
    sec_water_conc = np.where(sizes > 0.0, wc_sum / safe_sizes, 0.0).astype(np.float32)

    sec_vb_fallback = np.where(vb_cnt > 0.0, vb_sum / np.maximum(vb_cnt, 1.0), 0.0).astype(np.float32)
    sec_vb_m = snap.get("vwap_bias")
    if sec_vb_m is not None and slot < len(sec_vb_m):
        sv_raw = np.asarray(sec_vb_m[slot], dtype=np.float32)
        sec_vb = np.where(np.isfinite(sv_raw), sv_raw, sec_vb_fallback).astype(np.float32)
    else:
        sec_vb = sec_vb_fallback

    sec_score_m = snap.get("sector_score")
    if sec_score_m is not None and slot < len(sec_score_m):
        sc_raw = np.asarray(sec_score_m[slot], dtype=np.float32)
        sec_score = np.where(np.isfinite(sc_raw), sc_raw, 0.0).astype(np.float32)
    else:
        sec_score = np.zeros(n_sec, dtype=np.float32)

    # 规模与宽基词惩罚（抑制 200+ 股宽基概念淹没紧凑高纯度题材）
    size_penalty = np.where(
        sizes > 180.0, 0.40,
        np.where(sizes > 120.0, 0.55,
                 np.where(sizes > 60.0, 0.80,
                          np.where(sizes >= 5.0, 1.00, 0.70))),
    ).astype(np.float32)
    for gi, nm in enumerate(sectors):
        s_nm = str(nm or "")
        if any(kw in s_nm for kw in BROAD_UMBRELLA_KEYWORDS):
            size_penalty[gi] = min(float(size_penalty[gi]), 0.40)

    sec_compact_fs = np.clip(
        (
            sec_score * 0.45
            + purity_ratio * 100.0 * 0.30
            + np.clip(sec_vb * 8.0, -8.0, 12.0)
            + np.clip((sec_water_conc - 1.0) * 18.0, 0.0, 22.0)
        ) * size_penalty,
        0.0, 100.0,
    ).astype(np.float32)
    sec_compact_fs = np.where(sizes > 0.0, sec_compact_fs, 0.0).astype(np.float32)
    sec_rank_vb_pct = _percentile_rank_vec(sec_vb, sizes > 0.0)

    best_compact_fs = np.zeros(n_stk, dtype=np.float32)
    best_compact_sec_idx = np.full(n_stk, -1, dtype=np.int32)
    if use_edges:
        edge_fs = sec_compact_fs[g_i]
        order = np.argsort(edge_fs, kind="mergesort")
        best_compact_fs[s_i[order]] = edge_fs[order]
        best_compact_sec_idx[s_i[order]] = g_i[order]
    else:
        for gi, grp in enumerate(snap.get("groups") or ()):
            f_val = float(sec_compact_fs[gi])
            if f_val <= 0.0 or not len(grp):
                continue
            ga = np.asarray(grp, dtype=np.int32)
            upd = f_val > best_compact_fs[ga]
            if np.any(upd):
                tgt = ga[upd]
                best_compact_fs[tgt] = f_val
                best_compact_sec_idx[tgt] = gi

    return {
        "sec_compact_fs": sec_compact_fs,
        "sec_purity_ratio": purity_ratio,
        "sec_water_conc": sec_water_conc,
        "sec_active_peers": active_peers.astype(np.int32),
        "sec_vb": sec_vb,
        "sec_rank_vb_pct": sec_rank_vb_pct,
        "best_compact_fs": best_compact_fs,
        "best_compact_sec_idx": best_compact_sec_idx,
    }


def get_top3_compact_sectors_for_stock(
    snap: Dict[str, Any],
    stock_idx: int,
    sec_compact_fs: np.ndarray,
) -> List[Tuple[str, float, int]]:
    """返回指定个股所属纯度评分最高的 Top-3 紧凑题材 `(name, compact_fs, sec_idx)`。"""
    sectors = snap.get("sectors") or ()
    if stock_idx < 0 or len(sectors) == 0:
        return []
    sec_indices: List[int] = []
    stk_ids = snap.get("stock_ids")
    sec_ids = snap.get("sector_ids")
    if stk_ids is not None and sec_ids is not None and len(stk_ids) == len(sec_ids):
        hits = np.flatnonzero(np.asarray(stk_ids) == int(stock_idx))
        sec_indices = [int(sec_ids[h]) for h in hits.tolist()]
    else:
        for gi, grp in enumerate(snap.get("groups") or ()):
            if int(stock_idx) in grp:
                sec_indices.append(gi)
    items = [
        (str(sectors[gi]), round(float(sec_compact_fs[gi]), 1), int(gi))
        for gi in set(sec_indices)
        if 0 <= gi < len(sectors) and gi < len(sec_compact_fs)
    ]
    items.sort(key=lambda x: x[1], reverse=True)
    return items[:3]


def compute_cross_sectional_race_vec(
    *,
    dp_s: np.ndarray,
    vb_s: np.ndarray,
    stock_water_conc: np.ndarray,
    valid_mask: np.ndarray,
    in_pool: np.ndarray,
    water_snap: MarketWaterSnapshot,
    prev_rank_vb_30m: Optional[np.ndarray] = None,
    prev_rank_dp_30m: Optional[np.ndarray] = None,
) -> Dict[str, Any]:
    """
    双层横向赛马参照系：
    - 全市场层面：RankDP / RankVB / RankWater 及相对 30 分钟前跃升速度；
    - 观察池层面：池内整体强弱、相对池内同侪超额涨幅、池内综合排位；
    - 退潮逆势先手加权：大盘退潮中率先站上 VW 且逆势聚水的标的获得显式加权。
    """
    n = len(dp_s)
    valid = np.asarray(valid_mask, dtype=bool)
    pool_m = np.asarray(in_pool, dtype=bool) & valid

    dp_f = np.asarray(dp_s, dtype=np.float32)
    vb_f = np.asarray(vb_s, dtype=np.float32)
    wc_f = np.asarray(stock_water_conc, dtype=np.float32)

    rank_dp_pct = _percentile_rank_vec(dp_f, valid)
    rank_vb_pct = _percentile_rank_vec(vb_f, valid)
    rank_water_pct = _percentile_rank_vec(wc_f, valid & (wc_f > 0.0))

    if prev_rank_vb_30m is not None and len(prev_rank_vb_30m) == n:
        delta_rank_vb_30m = (rank_vb_pct - np.asarray(prev_rank_vb_30m, dtype=np.float32)).astype(np.float32)
    else:
        delta_rank_vb_30m = np.zeros(n, dtype=np.float32)

    if prev_rank_dp_30m is not None and len(prev_rank_dp_30m) == n:
        delta_rank_dp_30m = (rank_dp_pct - np.asarray(prev_rank_dp_30m, dtype=np.float32)).astype(np.float32)
    else:
        delta_rank_dp_30m = np.zeros(n, dtype=np.float32)

    pool_fin = pool_m & np.isfinite(dp_f)
    if np.any(pool_fin):
        p_dp = dp_f[pool_fin]
        pool_up_ratio = float(np.mean(p_dp > 0.0) * 100.0)
        pool_med_dp = float(np.median(p_dp))
        p_vb_m = pool_m & np.isfinite(vb_f)
        pool_med_vb = float(np.median(vb_f[p_vb_m])) if np.any(p_vb_m) else 0.0
        pool_excess_dp = np.where(np.isfinite(dp_f), dp_f - pool_med_dp, 0.0).astype(np.float32)
        comp_score = (rank_vb_pct * 0.45 + rank_dp_pct * 0.35 + rank_water_pct * 0.20).astype(np.float32)
        pool_rank_pct = _percentile_rank_vec(comp_score, pool_m)
    else:
        pool_up_ratio = 0.0
        pool_med_dp = 0.0
        pool_med_vb = 0.0
        pool_excess_dp = np.zeros(n, dtype=np.float32)
        pool_rank_pct = np.zeros(n, dtype=np.float32)

    is_ebb = (water_snap.mkt_up_ratio < 38.0) or (
        water_snap.wave_phase in (TIDE_WAVE_PANIC_EBB, TIDE_WAVE_DRY_EBB_TAIL)
    )
    if is_ebb:
        hit_counter = valid & (rank_vb_pct >= 85.0) & (wc_f >= 1.4)
        bonus_raw = 15.0 + np.clip((rank_vb_pct - 85.0) * 0.67, 0.0, 10.0)
        counter_ebb_bonus = np.where(hit_counter, bonus_raw, 0.0).astype(np.float32)
    else:
        counter_ebb_bonus = np.zeros(n, dtype=np.float32)

    return {
        "rank_dp_pct": rank_dp_pct,
        "rank_vb_pct": rank_vb_pct,
        "rank_water_pct": rank_water_pct,
        "delta_rank_vb_30m": delta_rank_vb_30m,
        "delta_rank_dp_30m": delta_rank_dp_30m,
        "pool_up_ratio": round(pool_up_ratio, 2),
        "pool_med_dp": round(pool_med_dp, 3),
        "pool_med_vb": round(pool_med_vb, 3),
        "pool_excess_dp": pool_excess_dp,
        "pool_rank_pct": pool_rank_pct,
        "counter_ebb_bonus": counter_ebb_bonus,
    }
