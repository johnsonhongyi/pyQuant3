# -*- coding: utf-8 -*-
"""
ats/fusion/pendulum_pool.py
---------------------------
钟摆异动观察池迭代引擎 & 每日分时走势方向（洗筹震荡 vs 破位杀跌）向量化判别器。

设计目标：
1. 纯 NumPy 向量化、严格因果（零未来函数）、单帧 5,580 股 `< 1.0ms`，可直接复用于 Stage 3 实时潮汐；
2. 解决“单点异动即开单”导致的高频假突破：
   异动入池 -> 跨日/日内分时方向甄别（破位杀跌剔除 / 洗筹震荡保留） -> 二次确认钟摆逃逸才触发开仓信号；
3. 支持 `to_dict()` / `from_dict()` 序列化，便于后续实盘跨日持久化与复盘。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

REGIME_BREAKDOWN = -1  # 🔴 破位杀跌（一票否决入池与持池）
REGIME_NEUTRAL = 0     # ⚪ 平庸震荡
REGIME_WASHOUT = 1     # 🟡 洗筹震荡 / 蓄势承接
REGIME_ESCAPE_UP = 2   # 🟢 强势逃逸 / 主升脱离

REGIME_LABELS: Dict[int, str] = {
    REGIME_BREAKDOWN: "🔴破位杀跌",
    REGIME_NEUTRAL: "⚪平庸震荡",
    REGIME_WASHOUT: "🟡洗筹震荡",
    REGIME_ESCAPE_UP: "🟢强势逃逸",
}


def classify_intraday_regime_vec(
    *,
    px: np.ndarray,
    vw: np.ndarray,
    v3: np.ndarray,
    v5: np.ndarray,
    day_high: np.ndarray,
    day_low: np.ndarray,
    day_pct: np.ndarray,
    mkt_med_pct: float,
    obv: np.ndarray,
    maobv: np.ndarray,
    vw_slope_pct: np.ndarray,
    abv_vw_ratio: np.ndarray,
    down_vol_share: np.ndarray,
    vwap_reject_cnt: np.ndarray,
    am_low: np.ndarray,
    pm_low: np.ndarray,
    hhmm_int: int,
) -> Dict[str, np.ndarray]:
    """
    全市场纯 NumPy 向量化分时走势方向判别：严格区分洗筹震荡 (+1) / 强势逃逸 (+2) / 破位杀跌 (-1)。
    """
    px_f = np.nan_to_num(px, nan=0.0).astype(np.float32)
    vw_f = np.nan_to_num(vw, nan=0.0).astype(np.float32)
    v3_f = np.nan_to_num(v3, nan=0.0).astype(np.float32)
    v5_f = np.nan_to_num(v5, nan=0.0).astype(np.float32)
    hi_f = np.nan_to_num(day_high, nan=0.0).astype(np.float32)
    lo_f = np.nan_to_num(day_low, nan=0.0).astype(np.float32)
    dp_f = np.nan_to_num(day_pct, nan=0.0).astype(np.float32)
    obv_f = np.nan_to_num(obv, nan=0.0)
    maobv_f = np.nan_to_num(maobv, nan=0.0)
    vws_f = np.nan_to_num(vw_slope_pct, nan=0.0).astype(np.float32)
    abv_f = np.nan_to_num(abv_vw_ratio, nan=0.0).astype(np.float32)
    dvs_f = np.nan_to_num(down_vol_share, nan=0.5).astype(np.float32)
    rej_i = np.nan_to_num(vwap_reject_cnt, nan=0).astype(np.int32)
    am_l = np.nan_to_num(am_low, nan=0.0).astype(np.float32)
    pm_l = np.nan_to_num(pm_low, nan=0.0).astype(np.float32)

    valid = np.isfinite(px) & (px_f > 0.0) & (vw_f > 0.0) & (hi_f > 0.0) & (lo_f > 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        rng = np.maximum(hi_f - lo_f, 1e-6)
        close_pos = np.where(valid, (px_f - lo_f) / rng, 0.0).astype(np.float32)
        rebound_pct = np.where(valid & (lo_f > 0.0), (px_f - lo_f) / lo_f * 100.0, 0.0).astype(np.float32)

    rel_strength = (dp_f - float(mkt_med_pct)).astype(np.float32)
    if hhmm_int < 1300:
        higher_low_pm = np.ones(len(px_f), dtype=bool)
    else:
        higher_low_pm = (am_l <= 0.0) | (pm_l <= 0.0) | (pm_l >= am_l * 0.992)

    # 1. 🔴 破位杀跌（任一满足即一票否决）
    bd_1 = (dp_f <= -2.5) & (close_pos < 0.35) & (px_f < vw_f * 0.995)
    bd_2 = (
        (v3_f > 0.0) & (v5_f > 0.0)
        & (px_f < v3_f * 0.995) & (px_f < v5_f * 0.995)
        & (obv_f < maobv_f) & (abv_f < 0.35)
    )
    bd_3 = (rej_i >= 2) & (px_f < vw_f * 0.992) & (dvs_f >= 0.56)
    bd_4 = (
        (hhmm_int >= 1330)
        & (am_l > 0.0) & (pm_l > 0.0)
        & (pm_l < am_l * 0.985)
        & (px_f < am_l * 0.995)
        & (obv_f < maobv_f)
    )
    m_breakdown = valid & (bd_1 | bd_2 | bd_3 | bd_4)

    # 2. 🟢 强势逃逸 / 主升脱离
    max_anchor = np.maximum(np.maximum(vw_f, v3_f), v5_f)
    m_escape = (
        valid & (~m_breakdown)
        & (px_f >= max_anchor * 0.998)
        & (obv_f >= maobv_f)
        & (close_pos >= 0.72)
        & (abv_f >= 0.45)
        & (vws_f >= -0.01)
        & (rel_strength >= 1.0)
        & higher_low_pm
    )

    # 3. 🟡 洗筹震荡 / 蓄势承接
    ws_1 = (abv_f >= 0.38) & (close_pos >= 0.45) & (dp_f >= -2.0) & ((v5_f <= 0.0) | (px_f >= v5_f * 0.985))
    ws_2 = (rebound_pct >= 1.8) & (close_pos >= 0.60) & (px_f >= vw_f * 0.996) & (obv_f >= maobv_f)
    ws_3 = (rel_strength >= 1.5) & (px_f >= vw_f * 0.995) & (close_pos >= 0.55)
    m_washout = valid & (~m_breakdown) & (~m_escape) & (ws_1 | ws_2 | ws_3)

    regime = np.zeros(len(px_f), dtype=np.int8)
    regime = np.where(m_breakdown, REGIME_BREAKDOWN, regime).astype(np.int8)
    regime = np.where(m_washout, REGIME_WASHOUT, regime).astype(np.int8)
    regime = np.where(m_escape, REGIME_ESCAPE_UP, regime).astype(np.int8)

    return {
        "regime": regime,
        "rel_strength": rel_strength,
        "higher_low_pm": higher_low_pm,
        "close_pos": close_pos,
    }


@dataclass
class PoolEntry:
    code: str
    entered_date: str
    last_date: str
    age_days: int = 0
    washout_days: int = 0
    had_shakeout: bool = False
    ref_low: float = 0.0
    peak_score: float = 0.0
    best_sector_fs: float = 0.0
    last_regime: int = REGIME_WASHOUT
    seed_reason: str = ""
    base_stage: str = ""
    trigger_break_px: float = 0.0
    stop_px: float = 0.0
    tp1_px: float = 0.0


class PendulumAnomalyPool:
    """
    跨日迭代钟摆异动观察池：
    - 异动/压缩/洗盘股先入池观察；
    - 每日收盘按分时走势方向迭代：洗筹震荡保留累计天数，破位杀跌/超时立即剔除；
    - 支持基于 `DailyHistoryCube` 严格因果预热与跨缺口日推进。
    """

    def __init__(self, entries: Optional[Dict[str, PoolEntry]] = None):
        self.entries: Dict[str, PoolEntry] = dict(entries or {})

    def __len__(self) -> int:
        return len(self.entries)

    def warm_seed_from_daily_cube(
        self,
        codes: Sequence[str],
        asof_date: str,
        daily_cube: Any,
        *,
        lookback: int = 3,
        max_pool_size: int = 250,
    ) -> int:
        """
        严格只使用 `< asof_date` 的已完成日线预热三段式蓄势观察池：
        - YELLOW_WAKE（红圈底座 + 黄圈温和放量唤醒或 OBV 临近/金叉）优先入池；
        - RED_CIRCLE（红圈极致缩量横盘底座）次优入池；
        - 同步携带预埋结构价位 `trigger_break_px` / `stop_px` / `tp1_px`。
        """
        del lookback  # 统一由 DailyHistoryCube.slice_for_day() 严格因果窗口计算
        dmat = daily_cube.slice_for_day(codes, asof_date)
        src_day = str(dmat.source_last_date or "")
        if not src_day or len(dmat.codes) == 0:
            return 0

        candidates: List[PoolEntry] = []
        red_arr = dmat.red_circle_ok
        yel_arr = dmat.yellow_wake_flag
        vs_arr = dmat.vol_shrink_ratio
        pl_arr = dmat.plat_lo
        trig_arr = dmat.trigger_break_px
        stop_arr = dmat.stop_px
        tp1_arr = dmat.tp1_px

        for i, c6 in enumerate(dmat.codes):
            if c6 in self.entries:
                continue
            is_yel = bool(yel_arr[i])
            is_red = bool(red_arr[i])
            if not (is_yel or is_red):
                continue
            vs = float(vs_arr[i]) if np.isfinite(vs_arr[i]) else 0.65
            if is_yel:
                stage = "YELLOW_WAKE"
                sc = 78.0 + min(18.0, max(0.0, (0.65 - vs) * 30.0))
            else:
                stage = "RED_CIRCLE"
                sc = 65.0 + min(15.0, max(0.0, (0.65 - vs) * 25.0))
            candidates.append(PoolEntry(
                code=str(c6),
                entered_date=src_day,
                last_date=src_day,
                age_days=1,
                washout_days=1,
                had_shakeout=is_yel,
                ref_low=float(pl_arr[i]) if np.isfinite(pl_arr[i]) else 0.0,
                peak_score=round(sc, 1),
                best_sector_fs=0.0,
                last_regime=REGIME_WASHOUT,
                seed_reason="three_phase_yellow_wake" if is_yel else "three_phase_red_circle",
                base_stage=stage,
                trigger_break_px=float(trig_arr[i]) if np.isfinite(trig_arr[i]) else 0.0,
                stop_px=float(stop_arr[i]) if np.isfinite(stop_arr[i]) else 0.0,
                tp1_px=float(tp1_arr[i]) if np.isfinite(tp1_arr[i]) else 0.0,
            ))

        if max_pool_size > 0 and len(candidates) > max_pool_size:
            candidates.sort(key=lambda e: (e.base_stage == "YELLOW_WAKE", e.peak_score), reverse=True)
            candidates = candidates[:max_pool_size]
        for ent in candidates:
            self.entries[ent.code] = ent
        return len(candidates)

    def advance_gap_days(
        self,
        gap_dates: Sequence[str],
        daily_cube: Any,
        *,
        max_age_days: int = 5,
    ) -> int:
        """
        在两个缓存交易日之间存在缺失交易日时（如 12-16..12-18），
        逐日按日线检查是否破位剔除并递增 age_days。
        返回被剔除的标的数。
        """
        if not gap_dates or not self.entries:
            return 0
        dates = list(getattr(daily_cube, "dates", ()))
        date_to_row = {d: i for i, d in enumerate(dates)}
        code_map = getattr(daily_cube, "code_to_idx", {})
        evicted = 0

        for ds in gap_dates:
            ri = date_to_row.get(ds)
            if ri is None:
                continue
            to_del: List[str] = []
            for code, ent in self.entries.items():
                ent.age_days += 1
                ent.last_date = ds
                if ent.age_days >= max_age_days:
                    to_del.append(code)
                    continue
                ci = code_map.get(code)
                if ci is None:
                    continue
                cd = float(daily_cube.close[ri, ci])
                od = float(daily_cube.open[ri, ci])
                prev_cd = float(daily_cube.close[ri - 1, ci]) if ri > 0 else od
                if not (np.isfinite(cd) and cd > 0.0):
                    continue
                if ent.ref_low > 0.0 and cd < ent.ref_low * 0.97:
                    to_del.append(code)
                elif od > 0.0 and prev_cd > 0.0 and cd < od * 0.97 and cd < prev_cd * 0.97:
                    to_del.append(code)
                else:
                    ent.washout_days += 1
            for code in to_del:
                self.entries.pop(code, None)
                evicted += 1
        return evicted

    def update_day_end(
        self,
        *,
        day: str,
        codes: Sequence[str],
        regime: np.ndarray,
        raw_escape_type: np.ndarray,
        raw_escape_score: np.ndarray,
        day_low: np.ndarray,
        day_close: np.ndarray,
        vol_ratio: np.ndarray,
        ma_spread_pct: np.ndarray,
        entry_gate_ok: np.ndarray,
        sector_fs: np.ndarray,
        max_age_days: int = 5,
        max_pool_size: int = 250,
    ) -> Dict[str, int]:
        """收盘后基于当日分时方向迭代观察池：破位/超期剔除，洗筹保留，新异动入池。"""
        added = 0
        kept = 0
        evicted = 0

        code_to_pos = {str(c): i for i, c in enumerate(codes)}
        to_del: List[str] = []
        for code, ent in self.entries.items():
            idx = code_to_pos.get(code)
            ent.age_days += 1
            ent.last_date = day
            if idx is None:
                if ent.age_days >= max_age_days:
                    to_del.append(code)
                continue
            reg = int(regime[idx])
            dc = float(day_close[idx]) if np.isfinite(day_close[idx]) else 0.0
            dl = float(day_low[idx]) if np.isfinite(day_low[idx]) else 0.0
            fs_v = float(sector_fs[idx]) if np.isfinite(sector_fs[idx]) else 0.0
            sc_v = float(raw_escape_score[idx]) if np.isfinite(raw_escape_score[idx]) else 0.0
            et_v = int(raw_escape_type[idx])

            if reg == REGIME_BREAKDOWN or (ent.ref_low > 0.0 and dc > 0.0 and dc < ent.ref_low * 0.97) or ent.age_days >= max_age_days:
                to_del.append(code)
                continue

            ent.last_regime = reg
            if reg in (REGIME_WASHOUT, REGIME_ESCAPE_UP):
                ent.washout_days += 1
            if et_v in (1, 3):
                ent.had_shakeout = True
            if sc_v > ent.peak_score:
                ent.peak_score = sc_v
            if fs_v > ent.best_sector_fs:
                ent.best_sector_fs = fs_v
            if dl > 0.0 and (ent.ref_low <= 0.0 or dl < ent.ref_low):
                # 仅在非破位且收盘收回时温和更新参考低点，防止破位后无限下移
                if reg in (REGIME_WASHOUT, REGIME_ESCAPE_UP):
                    ent.ref_low = min(ent.ref_low, dl) if ent.ref_low > 0.0 else dl
            kept += 1

        for code in to_del:
            self.entries.pop(code, None)
            evicted += 1

        # 新异动 / 压缩洗筹入池
        n = len(codes)
        for i in range(n):
            code = str(codes[i])
            if code in self.entries:
                continue
            if not bool(entry_gate_ok[i]):
                continue
            reg = int(regime[i])
            if reg == REGIME_BREAKDOWN:
                continue
            et_v = int(raw_escape_type[i])
            vr = float(vol_ratio[i]) if np.isfinite(vol_ratio[i]) else 0.0
            ms = float(ma_spread_pct[i]) if np.isfinite(ma_spread_pct[i]) else 99.0
            should_enter = (et_v > 0) or (ms <= 3.5 and vr >= 1.50 and reg in (REGIME_WASHOUT, REGIME_ESCAPE_UP))
            if not should_enter:
                continue
            dl = float(day_low[i]) if np.isfinite(day_low[i]) else 0.0
            sc_v = float(raw_escape_score[i]) if np.isfinite(raw_escape_score[i]) else 0.0
            fs_v = float(sector_fs[i]) if np.isfinite(sector_fs[i]) else 0.0
            self.entries[code] = PoolEntry(
                code=code,
                entered_date=day,
                last_date=day,
                age_days=0,
                washout_days=1 if reg in (REGIME_WASHOUT, REGIME_ESCAPE_UP) else 0,
                had_shakeout=(et_v in (1, 3)),
                ref_low=dl,
                peak_score=sc_v,
                best_sector_fs=fs_v,
                last_regime=reg,
                seed_reason=f"escape_{et_v}" if et_v > 0 else "compress_washout",
            )
            added += 1

        if max_pool_size > 0 and len(self.entries) > max_pool_size:
            ranked = sorted(
                self.entries.items(),
                key=lambda kv: (kv[1].washout_days > 0, kv[1].had_shakeout, kv[1].peak_score, kv[1].best_sector_fs),
                reverse=True,
            )
            keep_codes = {k for k, _ in ranked[:max_pool_size]}
            drop_codes = [k for k in list(self.entries.keys()) if k not in keep_codes]
            for k in drop_codes:
                self.entries.pop(k, None)
                evicted += 1

        return {"added": added, "kept": kept, "evicted": evicted, "total": len(self.entries)}

    def get_pool_masks(self, codes: Sequence[str]) -> Dict[str, np.ndarray]:
        n = len(codes)
        in_pool = np.zeros(n, dtype=bool)
        washout_days = np.zeros(n, dtype=np.int16)
        had_shakeout = np.zeros(n, dtype=bool)
        ref_low = np.zeros(n, dtype=np.float32)
        is_yellow_wake = np.zeros(n, dtype=bool)
        trigger_break_px = np.zeros(n, dtype=np.float32)
        stop_px = np.zeros(n, dtype=np.float32)
        if not self.entries:
            return {
                "in_pool": in_pool,
                "washout_days": washout_days,
                "had_shakeout": had_shakeout,
                "ref_low": ref_low,
                "is_yellow_wake": is_yellow_wake,
                "trigger_break_px": trigger_break_px,
                "stop_px": stop_px,
            }
        for i, c in enumerate(codes):
            ent = self.entries.get(str(c))
            if ent is not None:
                in_pool[i] = True
                washout_days[i] = int(ent.washout_days)
                had_shakeout[i] = bool(ent.had_shakeout)
                ref_low[i] = float(ent.ref_low)
                is_yellow_wake[i] = (ent.base_stage == "YELLOW_WAKE")
                trigger_break_px[i] = float(ent.trigger_break_px)
                stop_px[i] = float(ent.stop_px)
        return {
            "in_pool": in_pool,
            "washout_days": washout_days,
            "had_shakeout": had_shakeout,
            "ref_low": ref_low,
            "is_yellow_wake": is_yellow_wake,
            "trigger_break_px": trigger_break_px,
            "stop_px": stop_px,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entries": {c: asdict(ent) for c, ent in self.entries.items()},
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "PendulumAnomalyPool":
        if not isinstance(data, dict):
            return cls()
        raw = data.get("entries") or {}
        entries: Dict[str, PoolEntry] = {}
        for c, item in raw.items():
            if not isinstance(item, dict):
                continue
            try:
                entries[str(c)] = PoolEntry(**item)
            except Exception:
                continue
        return cls(entries)
