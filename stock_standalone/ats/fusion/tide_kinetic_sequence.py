# -*- coding: utf-8 -*-
"""
ats/fusion/tide_kinetic_sequence.py
-----------------------------------
逃逸后时间异动动能序列（K0~K4 状态机）、新老潮汐生态接替追踪器与赛马领跑护盾。

核心能力：
1. `KineticSequenceTracker`:
   - 纯 NumPy 向量化、严格因果（单帧 5,580 股 `< 1.5ms`）；
   - 追踪 `K1率先冒头 -> K2引领冲关 -> K3回踩锁仓 -> K4突发异动 -> K_FAIL` 完整时间异动序列；
   - 按首次冒头时刻与 `rank_vb_pct` 确定性分配 `first_mover_order`（时间先手顺位）；
2. `TideEcologyHandoffTracker`:
   - 检测老主线退潮降温的同时，非老主线高纯度新紧凑题材吸水共振冒头，触发 `ECOLOGY_HANDOFF`；
3. `should_apply_horse_race_shield`:
   - 当 `T+1` 标的仍稳居全市场前 5%（或前 10% + 强紧凑题材/新生态）时屏蔽普通移动止盈洗出。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from ats.fusion.pendulum_pool import REGIME_BREAKDOWN

K_FAIL = -1
K0_SILENT = 0
K1_EARLY_HEAD_UP = 1
K2_CHARGE_BREAK = 2
K3_PULLBACK_HOLD = 3
K4_SUDDEN_IMPULSE = 4

KINETIC_LABELS: Dict[int, str] = {
    K_FAIL: "🔴冲关失败",
    K0_SILENT: "⚪静默",
    K1_EARLY_HEAD_UP: "🚀率先冒头",
    K2_CHARGE_BREAK: "⚡引领冲关",
    K3_PULLBACK_HOLD: "🛡️回踩锁仓",
    K4_SUDDEN_IMPULSE: "💥突发异动",
}


class KineticSequenceTracker:
    """全市场向量化逃逸后时间异动序列与综合赛马动能状态机。"""

    def __init__(self, n_stocks: int):
        self.n_stocks = max(0, int(n_stocks))
        self.state = np.zeros(self.n_stocks, dtype=np.int8)
        self.head_up_slot = np.full(self.n_stocks, -1, dtype=np.int16)
        self.first_mover_order = np.zeros(self.n_stocks, dtype=np.int32)
        self.high_rank_hold_bars = np.zeros(self.n_stocks, dtype=np.int16)
        self.charge_peak_px = np.zeros(self.n_stocks, dtype=np.float32)
        self.horse_race_score = np.zeros(self.n_stocks, dtype=np.float32)
        self._next_mover_rank: int = 1

    def reset(self) -> None:
        self.state.fill(K0_SILENT)
        self.head_up_slot.fill(-1)
        self.first_mover_order.fill(0)
        self.high_rank_hold_bars.fill(0)
        self.charge_peak_px.fill(0.0)
        self.horse_race_score.fill(0.0)
        self._next_mover_rank = 1

    def step(
        self,
        *,
        slot: int,
        hhmm_int: int,
        px: np.ndarray,
        vw: np.ndarray,
        v3: np.ndarray,
        v5: np.ndarray,
        obv: np.ndarray,
        maobv: np.ndarray,
        close_pos: np.ndarray,
        regime: np.ndarray,
        rank_dp_pct: np.ndarray,
        rank_vb_pct: np.ndarray,
        delta_rank_vb_30m: np.ndarray,
        delta_rank_dp_30m: np.ndarray,
        stock_water_conc: np.ndarray,
        pool_excess_dp: np.ndarray,
        counter_ebb_bonus: np.ndarray,
        in_pool: np.ndarray,
        is_yellow_wake: np.ndarray,
        washout_days: np.ndarray,
        bias20_prev_pct: np.ndarray,
        compact_fs: np.ndarray,
        ecology_handoff_bonus: Optional[np.ndarray] = None,
    ) -> Dict[str, np.ndarray]:
        del hhmm_int
        n = self.n_stocks
        if n == 0:
            return {
                "state": self.state,
                "head_up_slot": self.head_up_slot,
                "first_mover_order": self.first_mover_order,
                "high_rank_hold_bars": self.high_rank_hold_bars,
                "horse_race_score": self.horse_race_score,
            }

        px_f = np.nan_to_num(np.asarray(px, dtype=np.float32), nan=0.0)
        vw_f = np.nan_to_num(np.asarray(vw, dtype=np.float32), nan=0.0)
        v3_f = np.nan_to_num(np.asarray(v3, dtype=np.float32), nan=0.0)
        v5_f = np.nan_to_num(np.asarray(v5, dtype=np.float32), nan=0.0)
        obv_f = np.nan_to_num(np.asarray(obv, dtype=np.float64), nan=0.0)
        maobv_f = np.nan_to_num(np.asarray(maobv, dtype=np.float64), nan=0.0)
        cp_f = np.nan_to_num(np.asarray(close_pos, dtype=np.float32), nan=0.0)
        reg_i = np.asarray(regime, dtype=np.int8)
        rdp = np.nan_to_num(np.asarray(rank_dp_pct, dtype=np.float32), nan=0.0)
        rvb = np.nan_to_num(np.asarray(rank_vb_pct, dtype=np.float32), nan=0.0)
        drvb = np.nan_to_num(np.asarray(delta_rank_vb_30m, dtype=np.float32), nan=0.0)
        drdp = np.nan_to_num(np.asarray(delta_rank_dp_30m, dtype=np.float32), nan=0.0)
        wc = np.nan_to_num(np.asarray(stock_water_conc, dtype=np.float32), nan=0.0)
        pex = np.nan_to_num(np.asarray(pool_excess_dp, dtype=np.float32), nan=0.0)
        ceb = np.nan_to_num(np.asarray(counter_ebb_bonus, dtype=np.float32), nan=0.0)
        ip = np.asarray(in_pool, dtype=bool)
        yw = np.asarray(is_yellow_wake, dtype=bool)
        wd = np.nan_to_num(np.asarray(washout_days, dtype=np.float32), nan=0.0)
        b20 = np.nan_to_num(np.asarray(bias20_prev_pct, dtype=np.float32), nan=0.0)
        cfs = np.nan_to_num(np.asarray(compact_fs, dtype=np.float32), nan=0.0)
        ehb = (
            np.nan_to_num(np.asarray(ecology_handoff_bonus, dtype=np.float32), nan=0.0)
            if (ecology_handoff_bonus is not None and len(ecology_handoff_bonus) == n)
            else np.zeros(n, dtype=np.float32)
        )

        valid = np.isfinite(px) & (px_f > 0.0) & (vw_f > 0.0)
        obv_ok = obv_f >= maobv_f
        is_fail = valid & (
            (reg_i == REGIME_BREAKDOWN)
            | ((self.head_up_slot >= 0) & (rvb < 40.0) & (~obv_ok))
        )

        max_anchor = np.maximum(np.maximum(vw_f, v3_f), v5_f)
        m_k4 = valid & (~is_fail) & (wc >= 3.0) & (drdp >= 30.0) & (cp_f >= 0.78) & (b20 <= 4.5) & obv_ok
        m_k1 = valid & (~is_fail) & (drvb >= 35.0) & (rvb >= 82.0) & (wc >= 1.5) & obv_ok & (b20 <= 5.5)
        m_k2 = (
            valid & (~is_fail)
            & (rvb >= 90.0) & (rdp >= 75.0)
            & (px_f >= max_anchor * 0.998)
            & (wc >= 1.8) & obv_ok
            & ((pex >= 1.5) | (cfs >= 55.0))
        )

        # 首次触发 K1 / K2 / K4 时冻结 head_up_slot 并按 rank_vb_pct 降序确定性分配先手顺位
        new_head = (m_k1 | m_k2 | m_k4) & (self.head_up_slot < 0)
        if np.any(new_head):
            new_idx = np.flatnonzero(new_head)
            order = new_idx[np.argsort(-rvb[new_idx], kind="mergesort")]
            self.head_up_slot[order] = np.int16(slot)
            self.first_mover_order[order] = np.arange(
                self._next_mover_rank, self._next_mover_rank + len(order), dtype=np.int32
            )
            self._next_mover_rank += len(order)
            self.charge_peak_px[order] = np.maximum(self.charge_peak_px[order], px_f[order])

        active_head = self.head_up_slot >= 0
        self.charge_peak_px = np.where(active_head & valid & (~is_fail), np.maximum(self.charge_peak_px, px_f), self.charge_peak_px)

        hold_ok = active_head & valid & (~is_fail) & (rvb >= 85.0) & (px_f >= vw_f * 0.996) & ((v3_f <= 0.0) | (px_f >= v3_f * 0.995))
        self.high_rank_hold_bars = np.where(hold_ok, np.minimum(self.high_rank_hold_bars + 1, 300), 0).astype(np.int16)

        m_k3 = (
            valid & (~is_fail) & active_head
            & ((int(slot) - self.head_up_slot) >= 15)
            & (self.high_rank_hold_bars >= 15)
            & (rvb >= 85.0)
            & (px_f >= vw_f * 0.996)
        )

        prev_st = self.state
        keep_prev = (prev_st > 0) & valid & (~is_fail) & (rvb >= 78.0) & (px_f >= vw_f * 0.995)
        nxt_st = np.where(
            is_fail, K_FAIL,
            np.where(
                m_k3, K3_PULLBACK_HOLD,
                np.where(
                    m_k4, K4_SUDDEN_IMPULSE,
                    np.where(
                        m_k2, K2_CHARGE_BREAK,
                        np.where(
                            m_k1, K1_EARLY_HEAD_UP,
                            np.where(keep_prev, prev_st, K0_SILENT),
                        ),
                    ),
                ),
            ),
        ).astype(np.int8)
        self.state = nxt_st

        # 综合赛马动能分 (0..100)
        fm = self.first_mover_order
        early_bonus = np.where(
            (fm > 0) & (fm <= 20),
            np.maximum(0.0, 10.0 - (fm.astype(np.float32) - 1.0) * 0.45),
            0.0,
        )
        base_bonus = np.where(yw, 10.0, np.where(ip, 4.0, 0.0)) + np.minimum(6.0, wd * 2.0)
        raw_score = (
            rvb * 0.28
            + rdp * 0.16
            + np.clip(drvb, 0.0, 100.0) * 0.14
            + np.clip((wc - 1.0) * 8.0, 0.0, 16.0)
            + cfs * 0.16
            + early_bonus
            + base_bonus
            + np.clip(ceb, 0.0, 20.0) * 0.6
            + np.clip(ehb, 0.0, 15.0)
        )
        self.horse_race_score = np.where(valid & (~is_fail) & (nxt_st >= 0), np.clip(raw_score, 0.0, 100.0), 0.0).astype(np.float32)

        return {
            "state": self.state,
            "head_up_slot": self.head_up_slot,
            "first_mover_order": self.first_mover_order,
            "high_rank_hold_bars": self.high_rank_hold_bars,
            "horse_race_score": self.horse_race_score,
        }


def count_sector_k12_stocks(snap: Dict[str, Any], kinetic_state: np.ndarray) -> np.ndarray:
    """向量化统计每个板块内处于 K1~K4 异动动能状态的股票数。"""
    sectors = snap.get("sectors") or ()
    n_sec = len(sectors)
    if n_sec == 0 or len(kinetic_state) == 0:
        return np.zeros(n_sec, dtype=np.int32)
    is_k = (np.asarray(kinetic_state, dtype=np.int8) >= K1_EARLY_HEAD_UP).astype(np.int32)
    stk_ids = snap.get("stock_ids")
    sec_ids = snap.get("sector_ids")
    if stk_ids is not None and sec_ids is not None and len(stk_ids) == len(sec_ids) and len(stk_ids) > 0:
        return np.bincount(
            np.asarray(sec_ids, dtype=np.int32),
            weights=is_k[np.asarray(stk_ids, dtype=np.int32)],
            minlength=n_sec,
        ).astype(np.int32)
    out = np.zeros(n_sec, dtype=np.int32)
    for gi, grp in enumerate(snap.get("groups") or ()):
        if len(grp):
            out[gi] = int(np.sum(is_k[np.asarray(grp, dtype=np.int32)]))
    return out


def map_sector_bonus_to_stocks(snap: Dict[str, Any], sec_bonus: np.ndarray) -> np.ndarray:
    """将板块级新生态接替加分按最大值映射至成分股。"""
    n_stk = len(snap.get("codes") or ())
    out = np.zeros(n_stk, dtype=np.float32)
    if n_stk == 0 or len(sec_bonus) == 0:
        return out
    sb = np.asarray(sec_bonus, dtype=np.float32)
    stk_ids = snap.get("stock_ids")
    sec_ids = snap.get("sector_ids")
    if stk_ids is not None and sec_ids is not None and len(stk_ids) == len(sec_ids) and len(stk_ids) > 0:
        s_i = np.asarray(stk_ids, dtype=np.int32)
        g_i = np.asarray(sec_ids, dtype=np.int32)
        eb = sb[g_i]
        nz = eb > 0.0
        if np.any(nz):
            order = np.argsort(eb[nz], kind="mergesort")
            out[s_i[nz][order]] = eb[nz][order]
    else:
        for gi, grp in enumerate(snap.get("groups") or ()):
            bv = float(sb[gi])
            if bv > 0.0 and len(grp):
                ga = np.asarray(grp, dtype=np.int32)
                out[ga] = np.maximum(out[ga], bv)
    return out


class TideEcologyHandoffTracker:
    """新老潮汐生态接替追踪器：老主线退潮降温 + 非老主线高纯度新题材聚水共振。"""

    def __init__(self, handoff_bonus: float = 12.0):
        self.handoff_bonus = float(handoff_bonus)
        self._day: str = ""
        self.old_tide_sectors: Set[str] = set()
        self.ebbing_sectors: Set[str] = set()
        self.new_ecology_sectors: Set[str] = set()
        self.sector_peak_fs: Dict[str, float] = {}
        self.handoff_events: List[Dict[str, Any]] = []

    def reset_day(self, day: str) -> None:
        self._day = str(day)
        self.old_tide_sectors.clear()
        self.ebbing_sectors.clear()
        self.new_ecology_sectors.clear()
        self.sector_peak_fs.clear()
        self.handoff_events.clear()

    def step(
        self,
        *,
        day: str,
        slot: int,
        hhmm_str: str,
        sectors: Sequence[str],
        sec_compact_fs: np.ndarray,
        sec_water_conc: np.ndarray,
        sec_rank_vb_pct: np.ndarray,
        sec_k12_counts: np.ndarray,
        is_market_ebb: bool = False,
    ) -> Tuple[List[Dict[str, Any]], np.ndarray]:
        if day != self._day:
            self.reset_day(day)
        n_sec = len(sectors)
        sec_bonus = np.zeros(n_sec, dtype=np.float32)
        if n_sec == 0:
            return [], sec_bonus

        # 1. 更新老主线与退潮板块（先记快照识别退潮，避免新生态在同帧爆发时被误标为老主线）
        prev_old = set(self.old_tide_sectors)
        for gi, raw_nm in enumerate(sectors):
            nm = str(raw_nm)
            fs = float(sec_compact_fs[gi]) if gi < len(sec_compact_fs) else 0.0
            wc = float(sec_water_conc[gi]) if gi < len(sec_water_conc) else 0.0
            pk = self.sector_peak_fs.get(nm, 0.0)
            if fs > pk:
                self.sector_peak_fs[nm] = fs
                pk = fs
            if nm in prev_old:
                if (fs <= 38.0 and (pk - fs) >= 18.0) or (wc > 0.0 and wc < 0.85 and fs < pk - 10.0):
                    self.ebbing_sectors.add(nm)

        # 2. 触发条件：已有老主线退潮 或 大盘整体退潮
        new_events: List[Dict[str, Any]] = []
        can_handoff = (len(self.ebbing_sectors) >= 1) or bool(is_market_ebb)
        if can_handoff:
            ebbing_sample = sorted(self.ebbing_sectors)[:3]
            for gi, raw_nm in enumerate(sectors):
                nm = str(raw_nm)
                wc = float(sec_water_conc[gi]) if gi < len(sec_water_conc) else 0.0
                rvb = float(sec_rank_vb_pct[gi]) if gi < len(sec_rank_vb_pct) else 0.0
                k_cnt = int(sec_k12_counts[gi]) if gi < len(sec_k12_counts) else 0
                if nm in self.new_ecology_sectors:
                    sec_bonus[gi] = self.handoff_bonus
                    continue
                if nm in prev_old:
                    continue
                if wc >= 1.5 and k_cnt >= 2 and rvb >= 85.0:
                    self.new_ecology_sectors.add(nm)
                    sec_bonus[gi] = self.handoff_bonus
                    evt = {
                        "type": "ECOLOGY_HANDOFF",
                        "day": str(day),
                        "slot": int(slot),
                        "hhmm": str(hhmm_str),
                        "new_sector": nm,
                        "old_ebbing": ebbing_sample,
                        "sec_water_conc": round(wc, 2),
                        "sec_rank_vb_pct": round(rvb, 1),
                        "k12_count": k_cnt,
                        "sec_compact_fs": round(float(sec_compact_fs[gi]), 1),
                    }
                    self.handoff_events.append(evt)
                    new_events.append(evt)

        # 3. 帧末将未成为新生态的高分板块纳入老主线集合（供后续帧监测其退潮）
        for gi, raw_nm in enumerate(sectors):
            nm = str(raw_nm)
            fs = float(sec_compact_fs[gi]) if gi < len(sec_compact_fs) else 0.0
            if fs >= 55.0 and nm not in self.new_ecology_sectors:
                self.old_tide_sectors.add(nm)

        return new_events, sec_bonus


def should_apply_horse_race_shield(
    rank_dp_pct: float,
    compact_fs: float = 0.0,
    is_new_ecology: bool = False,
) -> bool:
    """
    赛马领跑护盾：当 T+1 标的稳居全市场前 5%（或前 10% + 强紧凑题材/新生态）时，
    屏蔽常规 S1_TRAIL_TP 提前洗出，保住主升涨停波段。
    """
    rdp = float(rank_dp_pct)
    if rdp >= 95.0:
        return True
    if rdp >= 90.0 and (float(compact_fs) >= 65.0 or bool(is_new_ecology)):
        return True
    return False
