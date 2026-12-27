# -*- coding: utf-8 -*-
"""
crypto_tide_v3/v3_engine.py
---------------------------
24×7 数字货币潮汐钟摆 V3 严格因果适配引擎。

零修改复用现有 A 股 V3 核心模块：
- `ats.fusion.daily_position_matrix.DailyPositionMatrix` / `_compute_td_counts_vec`
- `ats.fusion.pendulum_pool.classify_intraday_regime_vec` / `PendulumAnomalyPool`
- `ats.fusion.tide_water_and_race.compute_market_water_slot` /
  `compute_compact_sector_attribution_slot` / `compute_cross_sectional_race_vec`
- `ats.fusion.tide_kinetic_sequence.KineticSequenceTracker` /
  `TideEcologyHandoffTracker` / `KINETIC_LABELS`
- `ats.execution_follow.pendulum_escape.detect_pendulum_escape_bar`

核心能力：
1. `build_crypto_daily_position_matrix()`：严格仅使用 `< asof_utc_day` 已完成日线
   构建三段式蓄势底座与预埋结构价位；
2. `CryptoTideV3Engine`：增量步进 24×7 UTC 分钟槽，同时输出水量波次、紧凑生态归因、
   双层赛马排位、K0~K4 动能序列、ECOLOGY_HANDOFF、E1/E2/E3 逃逸原型、V7/V8/V9/V10
   策略触发与逐项“差一点”门控审计；
3. `build_crypto_chart_payload()`：生成双击跟单策略视图所需的多日分时/日线、
   滚动 VW/3V/5V/20V、OBV(30)/MAOBV(30)、预埋线与模拟成交标注。
"""

from __future__ import annotations

import collections
import datetime
import math
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ats.execution_follow.pendulum_escape import (
    detect_pendulum_escape_bar,
    is_strong_uptrend_pullback_shield,
)
from ats.fusion.daily_position_matrix import DailyPositionMatrix, _compute_td_counts_vec
from ats.fusion.pendulum_pool import (
    REGIME_BREAKDOWN,
    REGIME_LABELS,
    PendulumAnomalyPool,
    classify_intraday_regime_vec,
)
from ats.fusion.tide_kinetic_sequence import (
    K0_SILENT,
    K1_EARLY_HEAD_UP,
    K2_CHARGE_BREAK,
    K3_PULLBACK_HOLD,
    K4_SUDDEN_IMPULSE,
    KINETIC_LABELS,
    K_FAIL,
    KineticSequenceTracker,
    TideEcologyHandoffTracker,
    count_sector_k12_stocks,
    map_sector_bonus_to_stocks,
)
from ats.fusion.tide_water_and_race import (
    TIDE_WAVE_CHOP,
    TIDE_WAVE_DRY_EBB_TAIL,
    TIDE_WAVE_DRY_FLOOD,
    TIDE_WAVE_FLOOD_STRONG,
    TIDE_WAVE_LABELS,
    TIDE_WAVE_PANIC_EBB,
    MarketWaterSnapshot,
    compute_compact_sector_attribution_slot,
    compute_cross_sectional_race_vec,
    compute_market_water_slot,
)
from crypto_tide_v3.config import (
    build_symbol_sector_matrix,
    format_crypto_price,
    format_local_date,
    format_local_dt,
    format_local_hhmm,
    get_crypto_name,
    get_crypto_sectors,
    get_local_tz_label,
)
from crypto_tide_v3.storage import ts_to_utc_day


def _utc_hhmm_and_mins(ts_sec: int) -> Tuple[int, str, int]:
    dt = datetime.datetime.fromtimestamp(int(ts_sec), tz=datetime.timezone.utc)
    hhmm_int = dt.hour * 100 + dt.minute
    hhmm_str = f"{dt.hour:02d}:{dt.minute:02d}"
    mins = dt.hour * 60 + dt.minute
    return hhmm_int, hhmm_str, mins


def build_crypto_daily_position_matrix(
    symbols: Sequence[str],
    asof_utc_day: str,
    daily_bars_by_sym: Dict[str, np.ndarray],
) -> DailyPositionMatrix:
    """
    严格因果构建数字货币日线定位矩阵与三段式蓄势底座。
    仅使用 `ts_to_utc_day(ts_sec) < asof_utc_day` 的已完成日线！
    """
    syms = tuple(str(s).strip().upper() for s in symbols)
    n = len(syms)

    # 收集严格早于 asof_utc_day 的所有历史日期并排序
    all_days_set: set[str] = set()
    filtered_by_sym: Dict[str, Tuple[List[str], np.ndarray]] = {}
    for sym in syms:
        arr = daily_bars_by_sym.get(sym)
        if arr is None or len(arr) == 0:
            continue
        days_s = [ts_to_utc_day(int(ts)) for ts in arr["ts_sec"]]
        keep_idx = [i for i, d in enumerate(days_s) if d < asof_utc_day]
        if not keep_idx:
            continue
        kept_days = [days_s[i] for i in keep_idx]
        kept_arr = arr[keep_idx]
        filtered_by_sym[sym] = (kept_days, kept_arr)
        all_days_set.update(kept_days)

    all_days = sorted(all_days_set)[-90:]  # 最多取近 90 个已完成日
    t_len = len(all_days)
    day_to_row = {d: i for i, d in enumerate(all_days)}
    source_last_date = all_days[-1] if all_days else ""

    closes = np.full((t_len, n), np.nan, dtype=np.float64)
    highs = np.full((t_len, n), np.nan, dtype=np.float64)
    lows = np.full((t_len, n), np.nan, dtype=np.float64)
    vols = np.zeros((t_len, n), dtype=np.float64)
    qvs = np.zeros((t_len, n), dtype=np.float64)

    for j, sym in enumerate(syms):
        pack = filtered_by_sym.get(sym)
        if not pack:
            continue
        k_days, k_arr = pack
        for r_i, d in enumerate(k_days):
            row = day_to_row.get(d)
            if row is None:
                continue
            closes[row, j] = float(k_arr[r_i]["close"])
            highs[row, j] = float(k_arr[r_i]["high"])
            lows[row, j] = float(k_arr[r_i]["low"])
            vols[row, j] = max(0.0, float(k_arr[r_i]["volume"]))
            qvs[row, j] = max(0.0, float(k_arr[r_i]["quote_vol"]))

    valid_mask = np.zeros(n, dtype=bool)
    ma5 = np.zeros(n, dtype=np.float32)
    ma10 = np.zeros(n, dtype=np.float32)
    ma20 = np.zeros(n, dtype=np.float32)
    ma_spread = np.full(n, 99.0, dtype=np.float32)
    ma20_slope = np.zeros(n, dtype=np.float32)
    bias20 = np.zeros(n, dtype=np.float32)
    prev_close = np.zeros(n, dtype=np.float32)
    prev_high = np.zeros(n, dtype=np.float32)
    prev_low = np.zeros(n, dtype=np.float32)
    prev_high_5d = np.zeros(n, dtype=np.float32)
    prev_low_5d = np.zeros(n, dtype=np.float32)
    avg_vol_5d = np.zeros(n, dtype=np.float32)
    hist_pv_2 = np.zeros(n, dtype=np.float64)
    hist_vol_2 = np.zeros(n, dtype=np.float64)
    hist_pv_4 = np.zeros(n, dtype=np.float64)
    hist_vol_4 = np.zeros(n, dtype=np.float64)
    hist_pv_19 = np.zeros(n, dtype=np.float64)
    hist_vol_19 = np.zeros(n, dtype=np.float64)

    imp_amp_pct = np.zeros(n, dtype=np.float32)
    plat_hi = np.zeros(n, dtype=np.float32)
    plat_lo = np.zeros(n, dtype=np.float32)
    plat_amp_pct = np.full(n, 99.0, dtype=np.float32)
    plat_avg_vol = np.zeros(n, dtype=np.float32)
    vol_shrink_ratio = np.full(n, 1.0, dtype=np.float32)
    higher_low_ok = np.zeros(n, dtype=bool)
    obv_above_maobv_prev = np.zeros(n, dtype=bool)
    red_circle_ok = np.zeros(n, dtype=bool)
    yellow_wake_flag = np.zeros(n, dtype=bool)
    trigger_break_px = np.zeros(n, dtype=np.float32)
    stop_px = np.zeros(n, dtype=np.float32)
    tp1_px = np.zeros(n, dtype=np.float32)

    if t_len > 0 and n > 0:
        # 前向填充收盘价用于 TD 计数
        ff_closes = closes.copy()
        for r in range(1, t_len):
            miss = ~np.isfinite(ff_closes[r])
            ff_closes[r, miss] = ff_closes[r - 1, miss]
        td_buy, td_sell = _compute_td_counts_vec(ff_closes)

        for j in range(n):
            c_col = closes[:, j]
            fin = np.isfinite(c_col) & (c_col > 0.0)
            if not np.any(fin):
                continue
            valid_idx = np.flatnonzero(fin)
            cv = c_col[valid_idx]
            hv = np.where(np.isfinite(highs[valid_idx, j]), highs[valid_idx, j], cv)
            lv = np.where(np.isfinite(lows[valid_idx, j]), lows[valid_idx, j], cv)
            vv = vols[valid_idx, j]
            qv = np.where(qvs[valid_idx, j] > 0.0, qvs[valid_idx, j], cv * vv)

            valid_mask[j] = True
            prev_close[j] = float(cv[-1])
            prev_high[j] = float(hv[-1])
            prev_low[j] = float(lv[-1])
            prev_high_5d[j] = float(np.max(hv[-5:]))
            prev_low_5d[j] = float(np.min(lv[-5:]))
            avg_vol_5d[j] = float(np.mean(vv[-5:])) if len(vv) >= 1 else 0.0

            m5 = float(np.mean(cv[-5:]))
            m10 = float(np.mean(cv[-10:]))
            m20 = float(np.mean(cv[-20:]))
            ma5[j] = m5
            ma10[j] = m10
            ma20[j] = m20
            if m20 > 0.0:
                bias20[j] = (float(cv[-1]) / m20 - 1.0) * 100.0
                ma_spread[j] = (max(m5, m10, m20) - min(m5, m10, m20)) / m20 * 100.0
            if len(cv) >= 25:
                m20_p5 = float(np.mean(cv[-25:-5]))
                if m20_p5 > 0.0:
                    ma20_slope[j] = (m20 / m20_p5 - 1.0) * 100.0

            hist_pv_2[j] = float(np.sum(qv[-2:]))
            hist_vol_2[j] = float(np.sum(vv[-2:]))
            hist_pv_4[j] = float(np.sum(qv[-4:]))
            hist_vol_4[j] = float(np.sum(vv[-4:]))
            hist_pv_19[j] = float(np.sum(qv[-19:]))
            hist_vol_19[j] = float(np.sum(vv[-19:]))

            # 日线 OBV vs MAOBV(10)
            if len(cv) >= 3:
                diffs = np.diff(cv)
                obv_s = np.concatenate([[0.0], np.cumsum(np.sign(diffs) * vv[1:])])
                maobv_w = min(10, len(obv_s))
                obv_above_maobv_prev[j] = bool(obv_s[-1] >= float(np.mean(obv_s[-maobv_w:])))

            # 三段式蓄势底座：前期异动(前8~30日) -> 近5日红圈窄幅缩量平台 -> 近3日黄圈温和放量唤醒
            p_win = min(5, len(cv))
            p_hi = float(np.max(hv[-p_win:]))
            p_lo = float(np.min(lv[-p_win:]))
            p_avg_v = float(np.mean(vv[-p_win:])) if p_win > 0 else 0.0
            plat_hi[j] = p_hi
            plat_lo[j] = p_lo
            plat_avg_vol[j] = p_avg_v
            if p_lo > 0.0:
                plat_amp_pct[j] = (p_hi - p_lo) / p_lo * 100.0

            if len(cv) >= 12:
                imp_slice_e = max(6, len(cv) - p_win)
                imp_slice_s = max(0, imp_slice_e - 25)
                imp_hi = float(np.max(hv[imp_slice_s:imp_slice_e]))
                imp_lo = float(np.min(lv[imp_slice_s:imp_slice_e]))
                imp_pk_v = float(np.max(vv[imp_slice_s:imp_slice_e])) if imp_slice_e > imp_slice_s else 0.0
                if imp_lo > 0.0:
                    imp_amp_pct[j] = (imp_hi - imp_lo) / imp_lo * 100.0
                    higher_low_ok[j] = bool(p_lo >= imp_lo * 1.005)
                if imp_pk_v > 0.0:
                    vol_shrink_ratio[j] = p_avg_v / imp_pk_v

            # 红圈条件（兼容加密高波动）
            red_ok = (
                imp_amp_pct[j] >= 10.0
                and plat_amp_pct[j] <= 16.5
                and vol_shrink_ratio[j] <= 0.75
                and bool(higher_low_ok[j])
            )
            red_circle_ok[j] = red_ok

            # 黄圈唤醒：近 3 日存在温和放量 (>= 1.15x 平台均量) 不破箱底 或 OBV 站上均线
            wake_vol = False
            if len(vv) >= 4 and p_avg_v > 0.0:
                recent_3_max_v = float(np.max(vv[-3:]))
                wake_vol = (recent_3_max_v >= p_avg_v * 1.15) and (float(np.min(lv[-3:])) >= p_lo * 0.992)
            yellow_wake_flag[j] = bool(red_ok and (wake_vol or obv_above_maobv_prev[j]))

            # 预埋条件单结构价位
            if p_hi > 0.0:
                tb_px = p_hi * 1.005
                trigger_break_px[j] = tb_px
                stop_px[j] = min(tb_px * 0.965, (p_lo * 0.975) if p_lo > 0.0 else tb_px * 0.965)
                tp1_px[j] = tb_px * 1.045
    else:
        td_buy = np.zeros(n, dtype=np.uint8)
        td_sell = np.zeros(n, dtype=np.uint8)

    entry_gate_ok = valid_mask & (td_sell < 7) & (bias20 <= 8.5)
    is_low_reversal = valid_mask & ((bias20 <= -3.5) | (td_buy >= 5))

    return DailyPositionMatrix(
        asof_date=asof_utc_day,
        source_last_date=source_last_date,
        codes=syms,
        valid_mask=valid_mask,
        ma5_prev=ma5,
        ma10_prev=ma10,
        ma20_prev=ma20,
        ma_spread_pct=ma_spread,
        ma20_slope_5d_pct=ma20_slope,
        bias20_prev_pct=bias20,
        prev_close=prev_close,
        prev_high=prev_high,
        prev_low=prev_low,
        prev_high_5d=prev_high_5d,
        prev_low_5d=prev_low_5d,
        avg_vol_5d=avg_vol_5d,
        td_buy=td_buy,
        td_sell=td_sell,
        hist_pv_2=hist_pv_2,
        hist_vol_2=hist_vol_2,
        hist_pv_4=hist_pv_4,
        hist_vol_4=hist_vol_4,
        hist_pv_19=hist_pv_19,
        hist_vol_19=hist_vol_19,
        entry_gate_ok=entry_gate_ok,
        is_low_reversal=is_low_reversal,
        imp_amp_pct=imp_amp_pct,
        plat_hi=plat_hi,
        plat_lo=plat_lo,
        plat_amp_pct=plat_amp_pct,
        plat_avg_vol=plat_avg_vol,
        vol_shrink_ratio=vol_shrink_ratio,
        higher_low_ok=higher_low_ok,
        obv_above_maobv_prev=obv_above_maobv_prev,
        red_circle_ok=red_circle_ok,
        yellow_wake_flag=yellow_wake_flag,
        trigger_break_px=trigger_break_px,
        stop_px=stop_px,
        tp1_px=tp1_px,
    )


@dataclass
class CryptoSymbolSignalState:
    symbol: str
    name: str
    sectors: List[str]
    compact_sector: str = ""
    compact_fs: float = 0.0
    top3_sectors: List[Tuple[str, float]] = field(default_factory=list)
    price: float = 0.0
    day_open: float = 0.0
    day_high: float = 0.0
    day_low: float = 0.0
    day_pct: float = 0.0
    vwap: float = 0.0
    vwap_bias_pct: float = 0.0
    v3: float = 0.0
    v5: float = 0.0
    v20: float = 0.0
    obv: float = 0.0
    maobv: float = 0.0
    obv_strong: bool = False
    vol_ratio: float = 1.0
    vw_slope_15m: float = 0.0
    regime: int = 0
    regime_label: str = "⚪平庸震荡"
    kinetic_state: int = K0_SILENT
    kinetic_label: str = "⚪静默"
    first_mover_order: int = 0
    horse_race_score: float = 0.0
    rank_dp_pct: float = 50.0
    rank_vb_pct: float = 50.0
    rank_water_pct: float = 50.0
    delta_rank_vb_30m: float = 0.0
    delta_rank_dp_30m: float = 0.0
    water_share_bps: float = 0.0
    water_conc: float = 1.0
    in_pool: bool = False
    red_circle_ok: bool = False
    yellow_wake_flag: bool = False
    imp_amp_pct: float = 0.0
    plat_amp_pct: float = 99.0
    vol_shrink_ratio: float = 1.0
    trigger_break_px: float = 0.0
    stop_px: float = 0.0
    tp1_px: float = 0.0
    bias20_prev_pct: float = 0.0
    td_sell: int = 0
    td_buy: int = 0
    escape_type: str = ""
    escape_label: str = ""
    escape_score: int = 0
    escape_reason: str = ""
    triggered_variants: List[str] = field(default_factory=list)
    audit_gates: List[Dict[str, Any]] = field(default_factory=list)
    ecology_handoff: bool = False
    fresh: bool = True

    def to_ui_row(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "sectors": self.sectors,
            "compact_sector": self.compact_sector,
            "compact_fs": round(self.compact_fs, 1),
            "top3_sectors": [(s, round(v, 1)) for s, v in self.top3_sectors],
            "price": round(self.price, 8),
            "price_text": format_crypto_price(self.price),
            "day_pct": round(self.day_pct, 2),
            "vwap": round(self.vwap, 8),
            "vwap_bias_pct": round(self.vwap_bias_pct, 2),
            "v3": round(self.v3, 8),
            "v5": round(self.v5, 8),
            "v20": round(self.v20, 8),
            "obv_strong": self.obv_strong,
            "vol_ratio": round(self.vol_ratio, 2),
            "vw_slope_15m": round(self.vw_slope_15m, 3),
            "regime": self.regime,
            "regime_label": self.regime_label,
            "kinetic_state": self.kinetic_state,
            "kinetic_label": self.kinetic_label,
            "first_mover_order": self.first_mover_order,
            "horse_race_score": round(self.horse_race_score, 1),
            "rank_dp_pct": round(self.rank_dp_pct, 1),
            "rank_vb_pct": round(self.rank_vb_pct, 1),
            "rank_water_pct": round(self.rank_water_pct, 1),
            "delta_rank_vb_30m": round(self.delta_rank_vb_30m, 1),
            "delta_rank_dp_30m": round(self.delta_rank_dp_30m, 1),
            "water_share_bps": round(self.water_share_bps, 1),
            "water_conc": round(self.water_conc, 2),
            "in_pool": self.in_pool,
            "red_circle_ok": self.red_circle_ok,
            "yellow_wake_flag": self.yellow_wake_flag,
            "imp_amp_pct": round(self.imp_amp_pct, 1),
            "plat_amp_pct": round(self.plat_amp_pct, 1),
            "vol_shrink_ratio": round(self.vol_shrink_ratio, 2),
            "trigger_break_px": round(self.trigger_break_px, 8),
            "stop_px": round(self.stop_px, 8),
            "tp1_px": round(self.tp1_px, 8),
            "bias20_prev_pct": round(self.bias20_prev_pct, 2),
            "td_sell": self.td_sell,
            "td_buy": self.td_buy,
            "escape_type": self.escape_type,
            "escape_label": self.escape_label,
            "escape_score": self.escape_score,
            "escape_reason": self.escape_reason,
            "triggered_variants": list(self.triggered_variants),
            "audit_gates": list(self.audit_gates),
            "ecology_handoff": self.ecology_handoff,
        }

    def to_feature_snapshot(self) -> Dict[str, Any]:
        """导出精简、全数值化的 V3 特征快照（用于自动迭代审计与赢输归因）。"""
        return {
            "price": round(float(self.price), 8),
            "day_pct": round(float(self.day_pct), 3),
            "vwap_bias_pct": round(float(self.vwap_bias_pct), 3),
            "vol_ratio": round(float(self.vol_ratio), 3),
            "vw_slope_15m": round(float(self.vw_slope_15m), 4),
            "obv_strong": bool(self.obv_strong),
            "regime": int(self.regime),
            "kinetic_state": int(self.kinetic_state),
            "first_mover_order": int(self.first_mover_order),
            "horse_race_score": round(float(self.horse_race_score), 2),
            "rank_dp_pct": round(float(self.rank_dp_pct), 2),
            "rank_vb_pct": round(float(self.rank_vb_pct), 2),
            "rank_water_pct": round(float(self.rank_water_pct), 2),
            "delta_rank_vb_30m": round(float(self.delta_rank_vb_30m), 2),
            "delta_rank_dp_30m": round(float(self.delta_rank_dp_30m), 2),
            "water_share_bps": round(float(self.water_share_bps), 2),
            "water_conc": round(float(self.water_conc), 3),
            "compact_sector": str(self.compact_sector),
            "compact_fs": round(float(self.compact_fs), 2),
            "in_pool": bool(self.in_pool),
            "red_circle_ok": bool(self.red_circle_ok),
            "yellow_wake_flag": bool(self.yellow_wake_flag),
            "imp_amp_pct": round(float(self.imp_amp_pct), 2),
            "plat_amp_pct": round(float(self.plat_amp_pct), 2),
            "vol_shrink_ratio": round(float(self.vol_shrink_ratio), 3),
            "bias20_prev_pct": round(float(self.bias20_prev_pct), 2),
            "td_sell": int(self.td_sell),
            "td_buy": int(self.td_buy),
            "escape_type": str(self.escape_type),
            "escape_score": int(self.escape_score),
            "ecology_handoff": bool(self.ecology_handoff),
            "triggered_variants": list(self.triggered_variants),
        }


@dataclass
class CryptoV3FrameResult:
    ts_sec: int
    utc_day: str
    hhmm_str: str
    slot_idx: int
    wave_phase: str
    wave_label: str
    mkt_up_ratio: float
    mkt_avg_dp: float
    mkt_med_dp: float
    mkt_water_vr: float
    mkt_water_accel: float
    mkt_cum_quote_vol: float
    sector_summaries: List[Dict[str, Any]]
    ecology_events: List[Dict[str, Any]]
    symbol_states: Dict[str, CryptoSymbolSignalState]
    is_warmup: bool = False
    local_hhmm_str: str = ""


class CryptoTideV3Engine:
    """
    24×7 数字货币潮汐钟摆 V3 增量步进引擎。
    维护跨 UTC 日滚动状态，零未来函数，可同时用于实时服务与离线快速回放。
    """

    def __init__(self, symbols: Sequence[str]) -> None:
        self.symbols: List[str] = [str(s).strip().upper() for s in symbols if str(s).strip()]
        self.n_stocks = len(self.symbols)
        self.sym_to_idx: Dict[str, int] = {s: i for i, s in enumerate(self.symbols)}
        self.sector_names, self.sym_to_secs = build_symbol_sector_matrix(self.symbols)
        self.n_sectors = len(self.sector_names)

        # 构建 sector_members 列表供紧凑题材纯度归因使用
        self.sector_members: List[np.ndarray] = []
        for si in range(self.n_sectors):
            mem = [j for j, sym in enumerate(self.symbols) if si in self.sym_to_secs.get(sym, [])]
            self.sector_members.append(np.array(mem, dtype=np.int32))
        self.sector_sizes = np.array([max(1, len(m)) for m in self.sector_members], dtype=np.float32)

        # 复用 A 股 V3 三个核心状态机
        self.pool = PendulumAnomalyPool()
        self.kinetic = KineticSequenceTracker(self.n_stocks)
        self.ecology = TideEcologyHandoffTracker()

        self.current_utc_day: str = ""
        self.dpm: Optional[DailyPositionMatrix] = None
        self.last_ts_sec: int = 0
        self.last_frame: Optional[CryptoV3FrameResult] = None

        # 当日累积数组
        self._last_px = np.zeros(self.n_stocks, dtype=np.float32)
        self._last_close_prev_min = np.zeros(self.n_stocks, dtype=np.float32)
        self._day_open = np.zeros(self.n_stocks, dtype=np.float32)
        self._day_high = np.zeros(self.n_stocks, dtype=np.float32)
        self._day_low = np.zeros(self.n_stocks, dtype=np.float32)
        self._day_cum_vol = np.zeros(self.n_stocks, dtype=np.float64)
        self._day_cum_amt = np.zeros(self.n_stocks, dtype=np.float64)
        self._abv_vw_bars = np.zeros(self.n_stocks, dtype=np.int32)
        self._tot_bars = np.zeros(self.n_stocks, dtype=np.int32)
        self._down_vol = np.zeros(self.n_stocks, dtype=np.float64)
        self._obv = np.zeros(self.n_stocks, dtype=np.float64)
        self._obv_hist: List[Deque[float]] = [collections.deque(maxlen=30) for _ in range(self.n_stocks)]
        self._vol_hist_30m: List[Deque[float]] = [collections.deque(maxlen=30) for _ in range(self.n_stocks)]
        self._amt_hist_30m: List[Deque[float]] = [collections.deque(maxlen=30) for _ in range(self.n_stocks)]
        self._vw_hist_15m: List[Deque[float]] = [collections.deque(maxlen=15) for _ in range(self.n_stocks)]
        self._rank_vb_hist: Deque[np.ndarray] = collections.deque(maxlen=31)
        self._rank_dp_hist: Deque[np.ndarray] = collections.deque(maxlen=31)
        self._am_low = np.zeros(self.n_stocks, dtype=np.float32)
        self._pm_low = np.zeros(self.n_stocks, dtype=np.float32)
        self._reject_cnt = np.zeros(self.n_stocks, dtype=np.int32)
        self._reject_state = np.zeros(self.n_stocks, dtype=np.int8)  # 0=ABOVE, 1=BELOW, 2=TOUCH
        self._reb_peak = np.zeros(self.n_stocks, dtype=np.float32)
        self._above_trig_run = np.zeros(self.n_stocks, dtype=np.int32)

    def _reset_day_accumulators(self, utc_day: str, daily_bars_by_sym: Dict[str, np.ndarray]) -> None:
        self.current_utc_day = utc_day
        self.dpm = build_crypto_daily_position_matrix(self.symbols, utc_day, daily_bars_by_sym)
        self.kinetic.reset()
        self.ecology.reset_day(utc_day)

        # 更新三段式蓄势池（跨日保留洗筹，新增红圈/黄圈标的）
        if self.dpm is not None:
            for j, sym in enumerate(self.symbols):
                if bool(self.dpm.yellow_wake_flag[j]) or bool(self.dpm.red_circle_ok[j]):
                    from ats.fusion.pendulum_pool import PoolEntry
                    if sym not in self.pool.entries:
                        self.pool.entries[sym] = PoolEntry(
                            code=sym,
                            entered_date=utc_day,
                            last_date=utc_day,
                            age_days=0,
                            washout_days=1 if bool(self.dpm.yellow_wake_flag[j]) else 0,
                            ref_low=float(self.dpm.plat_lo[j]),
                            base_stage="YELLOW_WAKE" if bool(self.dpm.yellow_wake_flag[j]) else "RED_CIRCLE",
                            trigger_break_px=float(self.dpm.trigger_break_px[j]),
                            stop_px=float(self.dpm.stop_px[j]),
                            tp1_px=float(self.dpm.tp1_px[j]),
                        )
                    else:
                        ent = self.pool.entries[sym]
                        ent.last_date = utc_day
                        ent.age_days += 1
                        ent.base_stage = "YELLOW_WAKE" if bool(self.dpm.yellow_wake_flag[j]) else ent.base_stage
                        ent.trigger_break_px = float(self.dpm.trigger_break_px[j])
                        ent.stop_px = float(self.dpm.stop_px[j])
                        ent.tp1_px = float(self.dpm.tp1_px[j])
                elif sym in self.pool.entries:
                    ent = self.pool.entries[sym]
                    if self.dpm.valid_mask[j] and float(self.dpm.prev_close[j]) < float(ent.ref_low) * 0.96:
                        self.pool.entries.pop(sym, None)
                    elif ent.age_days > 10:
                        self.pool.entries.pop(sym, None)
                    else:
                        ent.age_days += 1

        self._last_px.fill(0.0)
        self._last_close_prev_min.fill(0.0)
        self._day_open.fill(0.0)
        self._day_high.fill(0.0)
        self._day_low.fill(0.0)
        self._day_cum_vol.fill(0.0)
        self._day_cum_amt.fill(0.0)
        self._abv_vw_bars.fill(0)
        self._tot_bars.fill(0)
        self._down_vol.fill(0.0)
        self._obv.fill(0.0)
        self._am_low.fill(0.0)
        self._pm_low.fill(0.0)
        self._reject_cnt.fill(0)
        self._reject_state.fill(0)
        self._reb_peak.fill(0.0)
        self._above_trig_run.fill(0)
        self._rank_vb_hist.clear()
        self._rank_dp_hist.clear()
        for j in range(self.n_stocks):
            self._obv_hist[j].clear()
            self._vol_hist_30m[j].clear()
            self._amt_hist_30m[j].clear()
            self._vw_hist_15m[j].clear()

    def reset_all(self) -> None:
        """彻底清空跨日状态与分钟游标，避免重复预热时历史帧跳过当日累积。"""
        self.current_utc_day = ""
        self.dpm = None
        self.last_ts_sec = 0
        self.last_frame = None
        self.pool = PendulumAnomalyPool()
        self.kinetic.reset()
        self.ecology = TideEcologyHandoffTracker()
        self._last_px.fill(0.0)
        self._last_close_prev_min.fill(0.0)
        self._day_open.fill(0.0)
        self._day_high.fill(0.0)
        self._day_low.fill(0.0)
        self._day_cum_vol.fill(0.0)
        self._day_cum_amt.fill(0.0)
        self._abv_vw_bars.fill(0)
        self._tot_bars.fill(0)
        self._down_vol.fill(0.0)
        self._obv.fill(0.0)
        self._am_low.fill(0.0)
        self._pm_low.fill(0.0)
        self._reject_cnt.fill(0)
        self._reject_state.fill(0)
        self._reb_peak.fill(0.0)
        self._above_trig_run.fill(0)
        self._rank_vb_hist.clear()
        self._rank_dp_hist.clear()
        for j in range(self.n_stocks):
            self._obv_hist[j].clear()
            self._vol_hist_30m[j].clear()
            self._amt_hist_30m[j].clear()
            self._vw_hist_15m[j].clear()

    def _ensure_dpm(self, utc_day: str, daily_bars_by_sym: Optional[Dict[str, np.ndarray]]) -> None:
        if utc_day != self.current_utc_day or self.dpm is None:
            self._reset_day_accumulators(utc_day, daily_bars_by_sym or {})

    def _build_sector_member_arrays(self) -> Tuple[np.ndarray, np.ndarray]:
        """构建平铺 (member_stock_idx, member_sector_idx) 索引。"""
        stk_list: List[int] = []
        sec_list: List[int] = []
        for si, mem in enumerate(self.sector_members):
            for j in mem:
                stk_list.append(int(j))
                sec_list.append(si)
        return np.array(stk_list, dtype=np.int32), np.array(sec_list, dtype=np.int32)

    def _compute_compact_sectors(
        self,
        *,
        dp_s: np.ndarray,
        vb_s: np.ndarray,
        stock_water_conc: np.ndarray,
        valid_mask: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """适配 A 股 `compute_compact_sector_attribution_slot` 计算 6 大加密生态紧凑纯度。"""
        sec_score = np.zeros((1, self.n_sectors), dtype=np.float32)
        sec_vb_m = np.zeros((1, self.n_sectors), dtype=np.float32)
        for si, mem in enumerate(self.sector_members):
            if len(mem) == 0:
                continue
            m_ok = valid_mask[mem]
            if not np.any(m_ok):
                continue
            idx = mem[m_ok]
            dp_m = dp_s[idx]
            vb_m = vb_s[idx]
            avg_dp = float(np.mean(dp_m))
            avg_vb = float(np.mean(vb_m))
            up_r = float(np.mean(dp_m > 0.0))
            sec_vb_m[0, si] = avg_vb
            sec_score[0, si] = float(np.clip(50.0 + avg_dp * 8.0 + avg_vb * 6.0 + (up_r - 0.5) * 30.0, 0.0, 100.0))

        s_ids, g_ids = self._build_sector_member_arrays()
        snap = {
            "codes": self.symbols,
            "sectors": self.sector_names,
            "stock_ids": s_ids,
            "sector_ids": g_ids,
            "groups": self.sector_members,
            "vwap_bias": sec_vb_m,
            "sector_score": sec_score,
        }
        compact_mat = compute_compact_sector_attribution_slot(
            snap,
            0,
            stock_water_conc=stock_water_conc,
            stock_dp=dp_s,
            stock_vb=vb_s,
        )
        return (
            compact_mat["sec_compact_fs"].astype(np.float32),
            compact_mat["sec_water_conc"].astype(np.float32),
            compact_mat["sec_vb"].astype(np.float32),
            compact_mat["sec_rank_vb_pct"].astype(np.float32),
            compact_mat["best_compact_fs"].astype(np.float32),
            compact_mat["best_compact_sec_idx"].astype(np.int32),
        )

    def step_minute(
        self,
        ts_sec: int,
        bars_at_ts: Dict[str, Dict[str, float]],
        *,
        daily_bars_by_sym: Optional[Dict[str, np.ndarray]] = None,
        is_warmup: bool = False,
    ) -> CryptoV3FrameResult:
        """
        严格因果推进一个 UTC 分钟槽（零未来函数）。
        bars_at_ts: {symbol: {"open":, "high":, "low":, "close":, "volume":, "quote_vol":}}
        """
        ts_i = int(ts_sec)
        utc_day = ts_to_utc_day(ts_i)
        hhmm_int, hhmm_str, utc_mins = _utc_hhmm_and_mins(ts_i)
        self._ensure_dpm(utc_day, daily_bars_by_sym)
        assert self.dpm is not None

        n = self.n_stocks
        px_arr = np.zeros(n, dtype=np.float32)
        vw_arr = np.zeros(n, dtype=np.float32)
        v3_arr = np.zeros(n, dtype=np.float32)
        v5_arr = np.zeros(n, dtype=np.float32)
        v20_arr = np.zeros(n, dtype=np.float32)
        dp_arr = np.zeros(n, dtype=np.float32)
        vb_arr = np.zeros(n, dtype=np.float32)
        obv_arr = np.zeros(n, dtype=np.float64)
        maobv_arr = np.zeros(n, dtype=np.float64)
        vw_slope_arr = np.zeros(n, dtype=np.float32)
        abv_ratio_arr = np.zeros(n, dtype=np.float32)
        dvs_arr = np.full(n, 0.5, dtype=np.float32)
        amt_15m_arr = np.zeros(n, dtype=np.float64)
        amt_15m_prev_sum = 0.0
        valid_mask = np.zeros(n, dtype=bool)
        in_pool_arr = np.zeros(n, dtype=bool)
        washout_days_arr = np.zeros(n, dtype=np.float32)
        vol_ratio_arr = np.ones(n, dtype=np.float32)

        work_ratio = max(1.0 / 1440.0, float(utc_mins + 1) / 1440.0)
        avg_vol_5d = self.dpm.avg_vol_5d.astype(np.float64, copy=False)
        avg_amt_5d = np.where(
            self.dpm.hist_pv_4 > 0.0,
            self.dpm.hist_pv_4 / 4.0,
            np.maximum(0.0, avg_vol_5d * np.maximum(self.dpm.prev_close.astype(np.float64), 0.0)),
        )

        for j, sym in enumerate(self.symbols):
            b = bars_at_ts.get(sym)
            if b is None:
                px = float(self._last_px[j])
                if px > 0.0:
                    valid_mask[j] = True
                    px_arr[j] = px
            else:
                o = float(b.get("open", 0.0) or 0.0)
                h = float(b.get("high", 0.0) or 0.0)
                l = float(b.get("low", 0.0) or 0.0)
                c = float(b.get("close", 0.0) or 0.0)
                v = max(0.0, float(b.get("volume", 0.0) or 0.0))
                qv = max(0.0, float(b.get("quote_vol", 0.0) or 0.0))
                if qv <= 0.0:
                    qv = c * v
                if c > 0.0 and math.isfinite(c):
                    valid_mask[j] = True
                    if self._day_open[j] <= 0.0:
                        self._day_open[j] = o if o > 0.0 else c
                        self._day_high[j] = h if h > 0.0 else c
                        self._day_low[j] = l if l > 0.0 else c
                    else:
                        self._day_high[j] = max(self._day_high[j], h if h > 0.0 else c, c)
                        cand_l = l if l > 0.0 else c
                        self._day_low[j] = min(self._day_low[j], cand_l, c)

                    if utc_mins < 720:
                        self._am_low[j] = c if self._am_low[j] <= 0.0 else min(self._am_low[j], l if l > 0.0 else c)
                    else:
                        self._pm_low[j] = c if self._pm_low[j] <= 0.0 else min(self._pm_low[j], l if l > 0.0 else c)

                    # 增量累积量额（防止同 ts 重复计入，is_warmup 与实时都按每分钟一次调用）
                    if ts_i > self.last_ts_sec:
                        prev_c = float(self._last_close_prev_min[j])
                        self._day_cum_vol[j] += v
                        self._day_cum_amt[j] += qv
                        if prev_c > 0.0:
                            if c > prev_c:
                                self._obv[j] += v
                            elif c < prev_c:
                                self._obv[j] -= v
                                self._down_vol[j] += v
                        self._obv_hist[j].append(self._obv[j])
                        self._vol_hist_30m[j].append(v)
                        self._amt_hist_30m[j].append(qv)
                        self._last_close_prev_min[j] = c

                    self._last_px[j] = c
                    px_arr[j] = c

            if not valid_mask[j]:
                continue

            # 当日 VWAP 与滚动 3V / 5V / 20V
            cum_v = self._day_cum_vol[j]
            cum_a = self._day_cum_amt[j]
            vw = (cum_a / cum_v) if cum_v > 0.0 else float(px_arr[j])
            vw_arr[j] = vw

            tv3 = float(self.dpm.hist_vol_2[j]) + cum_v
            v3_arr[j] = (float(self.dpm.hist_pv_2[j]) + cum_a) / tv3 if tv3 > 0.0 else vw
            tv5 = float(self.dpm.hist_vol_4[j]) + cum_v
            v5_arr[j] = (float(self.dpm.hist_pv_4[j]) + cum_a) / tv5 if tv5 > 0.0 else vw
            tv20 = float(self.dpm.hist_vol_19[j]) + cum_v
            v20_arr[j] = (float(self.dpm.hist_pv_19[j]) + cum_a) / tv20 if tv20 > 0.0 else vw

            base_prev = float(self.dpm.prev_close[j]) if float(self.dpm.prev_close[j]) > 0.0 else float(self._day_open[j])
            if base_prev > 0.0:
                dp_arr[j] = (float(px_arr[j]) / base_prev - 1.0) * 100.0
            if vw > 0.0:
                vb_arr[j] = (float(px_arr[j]) / vw - 1.0) * 100.0

            if ts_i > self.last_ts_sec:
                self._tot_bars[j] += 1
                if px_arr[j] >= vw:
                    self._abv_vw_bars[j] += 1
                self._vw_hist_15m[j].append(vw)

                # 反抽 VWAP 受阻状态机
                if self._reject_state[j] == 0:
                    if px_arr[j] < vw * 0.9985:
                        self._reject_state[j] = 1
                elif self._reject_state[j] == 1:
                    if px_arr[j] >= vw * 0.9975:
                        self._reject_state[j] = 2
                        self._reb_peak[j] = float(px_arr[j])
                else:
                    if px_arr[j] >= vw * 1.0025:
                        self._reject_state[j] = 0
                    else:
                        self._reb_peak[j] = max(self._reb_peak[j], float(px_arr[j]))
                        if px_arr[j] < self._reb_peak[j] * 0.997 and px_arr[j] < vw * 0.9985:
                            self._reject_cnt[j] += 1
                            self._reject_state[j] = 1

            obv_arr[j] = self._obv[j]
            obv_q = self._obv_hist[j]
            maobv_arr[j] = float(sum(obv_q) / len(obv_q)) if obv_q else self._obv[j]

            vw_q = self._vw_hist_15m[j]
            if len(vw_q) >= 2 and vw_q[0] > 0.0:
                vw_slope_arr[j] = (vw / vw_q[0] - 1.0) * 100.0

            abv_ratio_arr[j] = float(self._abv_vw_bars[j]) / max(1, int(self._tot_bars[j]))
            dvs_arr[j] = float(self._down_vol[j] / cum_v) if cum_v > 0.0 else 0.5

            aq = list(self._amt_hist_30m[j])
            a15_now = sum(aq[-15:]) if aq else 0.0
            a15_prev = sum(aq[:-15]) if len(aq) > 15 else a15_now
            amt_15m_arr[j] = a15_now
            amt_15m_prev_sum += a15_prev

            av_amt5 = avg_amt_5d[j]
            vol_ratio_arr[j] = float((cum_a / work_ratio) / av_amt5) if av_amt5 > 0.0 else 1.0

            ent = self.pool.entries.get(sym)
            if ent is not None:
                in_pool_arr[j] = True
                washout_days_arr[j] = float(ent.washout_days)

        # 1. 全市场水量与 5 态潮汐波次（统一使用 USDT quote_vol 消除 PEPE 等超低价币种量纲失真）
        water: MarketWaterSnapshot = compute_market_water_slot(
            cum_vol=self._day_cum_amt,
            cum_amt=self._day_cum_amt,
            vol_15m=amt_15m_arr,
            mkt_vol_15m_prev=amt_15m_prev_sum,
            avg_vol_5d=avg_amt_5d,
            dp_s=dp_arr,
            valid_mask=valid_mask,
            hhmm_int=hhmm_int,
            work_ratio=work_ratio,
        )
        # 对 24h 均匀市场按 work_ratio 校准波次判定（避免套用 A 股 U 型曲线）
        wave_phase = self._classify_crypto_wave_phase(
            water.mkt_up_ratio, water.mkt_med_dp, water.mkt_water_vr, water.mkt_water_accel
        )
        wave_label = TIDE_WAVE_LABELS.get(wave_phase, "〰️震荡轮动")

        # 2. 紧凑加密生态纯度归因
        sec_cfs, sec_wc, sec_vb, sec_rank_vb, stock_cfs, _stock_sec_idx = self._compute_compact_sectors(
            dp_s=dp_arr,
            vb_s=vb_arr,
            stock_water_conc=water.stock_water_conc,
            valid_mask=valid_mask,
        )

        # 3. 双层横向赛马参照系（复用 A 股向量化函数）
        prev_vb_30 = self._rank_vb_hist[0] if len(self._rank_vb_hist) >= 15 else None
        prev_dp_30 = self._rank_dp_hist[0] if len(self._rank_dp_hist) >= 15 else None
        water_for_race = MarketWaterSnapshot(
            hhmm_int=water.hhmm_int,
            wave_phase=wave_phase,
            wave_label=wave_label,
            mkt_up_ratio=water.mkt_up_ratio,
            mkt_avg_dp=water.mkt_avg_dp,
            mkt_med_dp=water.mkt_med_dp,
            mkt_cum_vol=water.mkt_cum_vol,
            mkt_cum_amt=water.mkt_cum_amt,
            mkt_avg_vol_5d=water.mkt_avg_vol_5d,
            mkt_water_vr=water.mkt_water_vr,
            mkt_water_norm_vr=water.mkt_water_vr,
            mkt_vol_15m=water.mkt_vol_15m,
            mkt_water_accel=water.mkt_water_accel,
            stock_water_share_bps=water.stock_water_share_bps,
            stock_water_conc=water.stock_water_conc,
        )
        race = compute_cross_sectional_race_vec(
            dp_s=dp_arr,
            vb_s=vb_arr,
            stock_water_conc=water.stock_water_conc,
            valid_mask=valid_mask,
            in_pool=in_pool_arr if np.any(in_pool_arr) else valid_mask,
            water_snap=water_for_race,
            prev_rank_vb_30m=prev_vb_30,
            prev_rank_dp_30m=prev_dp_30,
        )
        if ts_i > self.last_ts_sec:
            self._rank_vb_hist.append(race["rank_vb_pct"].copy())
            self._rank_dp_hist.append(race["rank_dp_pct"].copy())

        # 4. 分时走势方向判别（洗筹震荡 vs 强势逃逸 vs 破位杀跌）
        reg_res = classify_intraday_regime_vec(
            px=px_arr,
            vw=vw_arr,
            v3=v3_arr,
            v5=v5_arr,
            day_high=self._day_high,
            day_low=self._day_low,
            day_pct=dp_arr,
            mkt_med_pct=water.mkt_med_dp,
            obv=obv_arr,
            maobv=maobv_arr,
            vw_slope_pct=vw_slope_arr,
            abv_vw_ratio=abv_ratio_arr,
            down_vol_share=dvs_arr,
            vwap_reject_cnt=self._reject_cnt,
            am_low=self._am_low,
            pm_low=self._pm_low,
            hhmm_int=hhmm_int,
        )
        regime_arr = reg_res["regime"]
        close_pos_arr = reg_res["close_pos"]

        # 5. K0~K4 动能序列与生态接替（复用 A 股追踪器）
        k_out = self.kinetic.step(
            slot=utc_mins,
            hhmm_int=hhmm_int,
            px=px_arr,
            vw=vw_arr,
            v3=v3_arr,
            v5=v5_arr,
            obv=obv_arr,
            maobv=maobv_arr,
            close_pos=close_pos_arr,
            regime=regime_arr,
            rank_dp_pct=race["rank_dp_pct"],
            rank_vb_pct=race["rank_vb_pct"],
            delta_rank_vb_30m=race["delta_rank_vb_30m"],
            delta_rank_dp_30m=race["delta_rank_dp_30m"],
            stock_water_conc=water.stock_water_conc,
            pool_excess_dp=race["pool_excess_dp"],
            counter_ebb_bonus=race["counter_ebb_bonus"],
            in_pool=in_pool_arr,
            is_yellow_wake=self.dpm.yellow_wake_flag,
            washout_days=washout_days_arr,
            bias20_prev_pct=self.dpm.bias20_prev_pct,
            compact_fs=stock_cfs,
        )

        # 统计各生态板块的 K1/K2 率先冒头个数用于生态接替
        sec_k12 = np.zeros(self.n_sectors, dtype=np.int32)
        for si, mem in enumerate(self.sector_members):
            if len(mem) > 0:
                sec_k12[si] = int(np.sum((k_out["state"][mem] == K1_EARLY_HEAD_UP) | (k_out["state"][mem] == K2_CHARGE_BREAK)))
        is_mkt_ebb = wave_phase in (TIDE_WAVE_PANIC_EBB, TIDE_WAVE_DRY_EBB_TAIL) or (water.mkt_up_ratio < 38.0)
        eco_events, _eco_bonus = self.ecology.step(
            day=utc_day,
            slot=utc_mins,
            hhmm_str=hhmm_str,
            sectors=self.sector_names,
            sec_compact_fs=sec_cfs,
            sec_water_conc=sec_wc,
            sec_rank_vb_pct=sec_rank_vb,
            sec_k12_counts=sec_k12,
            is_market_ebb=is_mkt_ebb,
        )
        new_eco_secs = {str(e.get("new_sector", "")) for e in eco_events if e.get("new_sector")}

        # 6. 组装板块摘要与每只币种的 V3 信号 / 变体触发 / “差一点”门控审计
        sector_summaries: List[Dict[str, Any]] = []
        for si, s_name in enumerate(self.sector_names):
            sector_summaries.append({
                "name": s_name,
                "compact_fs": round(float(sec_cfs[si]), 1),
                "water_conc": round(float(sec_wc[si]), 2),
                "vb": round(float(sec_vb[si]), 2),
                "k12_count": int(sec_k12[si]),
                "size": int(len(self.sector_members[si])),
                "handoff": s_name in new_eco_secs,
            })
        sector_summaries.sort(key=lambda x: x["compact_fs"], reverse=True)

        sym_states: Dict[str, CryptoSymbolSignalState] = {}
        for j, sym in enumerate(self.symbols):
            secs = get_crypto_sectors(sym)
            top3 = sorted(
                [(self.sector_names[si], float(sec_cfs[si])) for si in self.sym_to_secs.get(sym, [])],
                key=lambda x: x[1],
                reverse=True,
            )[:3]
            c_sec = top3[0][0] if top3 else (secs[0] if secs else "主流权重")
            c_fs = top3[0][1] if top3 else 0.0
            eco_hit = any(s in new_eco_secs for s in secs)

            # 复用 A 股钟摆逃逸原型（24×7 全天候允许盘中强突破）
            esc_res = None
            if valid_mask[j] and px_arr[j] > 0.0 and vw_arr[j] > 0.0:
                d_info = {
                    "td_sell": int(self.dpm.td_sell[j]),
                    "td_buy": int(self.dpm.td_buy[j]),
                    "bias20_prev_pct": float(self.dpm.bias20_prev_pct[j]),
                    "ma_spread_pct": float(self.dpm.ma_spread_pct[j]),
                    "ma20_slope_5d_pct": float(self.dpm.ma20_slope_5d_pct[j]),
                    "ma5_prev": float(self.dpm.ma5_prev[j]),
                    "ma10_prev": float(self.dpm.ma10_prev[j]),
                    "ma20_prev": float(self.dpm.ma20_prev[j]),
                    "zone": "LOW_REVERSAL" if bool(self.dpm.is_low_reversal[j]) else (
                        "HIGH_EXHAUSTION" if float(self.dpm.bias20_prev_pct[j]) > 8.5 else "MID_TREND"
                    ),
                }
                esc_res = detect_pendulum_escape_bar(
                    price=float(px_arr[j]),
                    day_high=float(self._day_high[j]),
                    day_low=float(self._day_low[j]),
                    vw=float(vw_arr[j]),
                    v3=float(v3_arr[j]),
                    v5=float(v5_arr[j]),
                    v20=float(v20_arr[j]),
                    vw_slope_pct=float(vw_slope_arr[j]),
                    obv=float(obv_arr[j]),
                    maobv=float(maobv_arr[j]),
                    hhmm="14:30",
                    vol_ratio=float(vol_ratio_arr[j]),
                    d_info=d_info,
                    allow_intraday_strong=True,
                )

            k_st = int(k_out["state"][j])
            hr_score = float(k_out["horse_race_score"][j])
            obv_ok = bool(obv_arr[j] >= maobv_arr[j])
            r_dp = float(race["rank_dp_pct"][j])
            r_vb = float(race["rank_vb_pct"][j])
            w_conc = float(water.stock_water_conc[j])
            tb_px = float(self.dpm.trigger_break_px[j])
            st_px = float(self.dpm.stop_px[j])
            tp_px = float(self.dpm.tp1_px[j])

            # 严格对齐 ATS 潮汐钟摆 V3 最终策略高阈值门控（tide_pendulum_backtest.py L1324-1378）
            if ts_i > self.last_ts_sec:
                if tb_px > 0.0 and float(px_arr[j]) >= tb_px:
                    self._above_trig_run[j] += 1
                else:
                    self._above_trig_run[j] = 0

            utc_calm_ok = utc_mins >= 15  # 避开 00:00 UTC 跨日首 15m 量能毛刺
            entry_gate = bool(self.dpm.entry_gate_ok[j])
            not_bd = int(regime_arr[j]) != REGIME_BREAKDOWN
            dp_val = float(dp_arr[j])
            max_anc = max(float(vw_arr[j]), float(v3_arr[j]), float(v5_arr[j]))
            base_pool = (bool(in_pool_arr[j]) or bool(self.dpm.red_circle_ok[j])) and entry_gate and not_bd and (dp_val <= 6.5)

            triggered: List[str] = []
            if (
                utc_calm_ok
                and base_pool
                and k_st in (K2_CHARGE_BREAK, K3_PULLBACK_HOLD, K4_SUDDEN_IMPULSE)
                and obv_ok
                and r_vb >= 88.0
                and hr_score >= 62.0
                and w_conc >= 1.4
            ):
                triggered.append("V7_RACE_KINETIC")
            if (
                utc_calm_ok
                and base_pool
                and wave_phase in (TIDE_WAVE_DRY_EBB_TAIL, TIDE_WAVE_PANIC_EBB, TIDE_WAVE_DRY_FLOOD)
                and k_st in (K2_CHARGE_BREAK, K3_PULLBACK_HOLD)
                and w_conc >= 1.8
                and r_vb >= 92.0
                and obv_ok
                and float(px_arr[j]) >= max_anc * 0.998
                and dp_val >= 0.0
            ):
                triggered.append("V8_WATER_COUNTER_EBB")
            if (
                utc_calm_ok
                and base_pool
                and ((k_st >= K2_CHARGE_BREAK) or (k_st == K1_EARLY_HEAD_UP and eco_hit))
                and (c_fs >= 40.0 or eco_hit)
                and w_conc >= 1.5
                and obv_ok
            ):
                triggered.append("V9_ECOLOGY_HANDOFF")
            if (
                utc_calm_ok
                and bool(self.dpm.red_circle_ok[j])
                and entry_gate
                and not_bd
                and tb_px > 0.0
                and (float(self._day_open[j]) <= 0.0 or float(self._day_open[j]) <= tb_px * 1.02)
                and int(self._above_trig_run[j]) >= 2
                and float(px_arr[j]) >= tb_px
                and float(px_arr[j]) <= tb_px * 1.03
                and float(px_arr[j]) >= float(vw_arr[j]) * 0.998
                and obv_ok
                and r_vb >= 88.0
                and w_conc >= 1.6
                and dp_val <= 4.5
            ):
                triggered.append("V10_PREPLACED_TRUE_BREAK")
            if (
                utc_calm_ok
                and (esc_res is not None)
                and entry_gate
                and not_bd
                and obv_ok
                and r_vb >= 75.0
                and w_conc >= 1.2
                and hr_score >= 55.0
            ):
                triggered.append("ESCAPE_E1_E2_E3")

            # “差一点”逐项门控审计表（同步严格 V3 实测阈值）
            audit_gates = [
                {"gate": "日线总闸(Bias20<=8.5% & TD卖<7)", "ok": entry_gate,
                 "value": f"B20={self.dpm.bias20_prev_pct[j]:+.1f}%, TD卖={int(self.dpm.td_sell[j])}"},
                {"gate": "三段蓄势红圈底座", "ok": bool(self.dpm.red_circle_ok[j]),
                 "value": f"异动{self.dpm.imp_amp_pct[j]:.1f}% / 平台{self.dpm.plat_amp_pct[j]:.1f}% / 缩量{self.dpm.vol_shrink_ratio[j]:.2f}x"},
                {"gate": "黄圈温和唤醒", "ok": bool(self.dpm.yellow_wake_flag[j]),
                 "value": "已唤醒" if bool(self.dpm.yellow_wake_flag[j]) else "待唤醒"},
                {"gate": "OBV 站上 MAOBV(30)", "ok": obv_ok,
                 "value": f"OBV {obv_arr[j]:.0f} vs {maobv_arr[j]:.0f}"},
                {"gate": "站稳当日 VWAP", "ok": bool(vw_arr[j] > 0 and px_arr[j] >= vw_arr[j] * 0.999),
                 "value": f"乖离{vb_arr[j]:+.2f}%"},
                {"gate": "横向赛马 RankVB>=88%", "ok": bool(r_vb >= 88.0),
                 "value": f"RankVB={r_vb:.1f}% / Δ30m={race['delta_rank_vb_30m'][j]:+.1f}%"},
                {"gate": "吸水集中度 >=1.5x", "ok": bool(w_conc >= 1.5),
                 "value": f"{w_conc:.2f}x (占{water.stock_water_share_bps[j]:.0f}bps)"},
                {"gate": "紧凑题材共振(fs>=55)", "ok": bool(c_fs >= 55.0),
                 "value": f"{c_sec} {c_fs:.1f}分"},
                {"gate": "突破预埋价(连续2根)", "ok": bool(tb_px > 0 and px_arr[j] >= tb_px and int(self._above_trig_run[j]) >= 2),
                 "value": f"{format_crypto_price(px_arr[j])} vs {format_crypto_price(tb_px)} ({int(self._above_trig_run[j])}根)"},
            ]

            sym_states[sym] = CryptoSymbolSignalState(
                symbol=sym,
                name=get_crypto_name(sym),
                sectors=secs,
                compact_sector=c_sec,
                compact_fs=c_fs,
                top3_sectors=top3,
                price=float(px_arr[j]),
                day_open=float(self._day_open[j]),
                day_high=float(self._day_high[j]),
                day_low=float(self._day_low[j]),
                day_pct=float(dp_arr[j]),
                vwap=float(vw_arr[j]),
                vwap_bias_pct=float(vb_arr[j]),
                v3=float(v3_arr[j]),
                v5=float(v5_arr[j]),
                v20=float(v20_arr[j]),
                obv=float(obv_arr[j]),
                maobv=float(maobv_arr[j]),
                obv_strong=obv_ok,
                vol_ratio=float(vol_ratio_arr[j]),
                vw_slope_15m=float(vw_slope_arr[j]),
                regime=int(regime_arr[j]),
                regime_label=REGIME_LABELS.get(int(regime_arr[j]), "⚪平庸震荡"),
                kinetic_state=k_st,
                kinetic_label=KINETIC_LABELS.get(k_st, "⚪静默"),
                first_mover_order=int(k_out["first_mover_order"][j]),
                horse_race_score=hr_score,
                rank_dp_pct=r_dp,
                rank_vb_pct=r_vb,
                rank_water_pct=float(race["rank_water_pct"][j]),
                delta_rank_vb_30m=float(race["delta_rank_vb_30m"][j]),
                delta_rank_dp_30m=float(race["delta_rank_dp_30m"][j]),
                water_share_bps=float(water.stock_water_share_bps[j]),
                water_conc=w_conc,
                in_pool=bool(in_pool_arr[j]),
                red_circle_ok=bool(self.dpm.red_circle_ok[j]),
                yellow_wake_flag=bool(self.dpm.yellow_wake_flag[j]),
                imp_amp_pct=float(self.dpm.imp_amp_pct[j]),
                plat_amp_pct=float(self.dpm.plat_amp_pct[j]),
                vol_shrink_ratio=float(self.dpm.vol_shrink_ratio[j]),
                trigger_break_px=tb_px,
                stop_px=st_px,
                tp1_px=tp_px,
                bias20_prev_pct=float(self.dpm.bias20_prev_pct[j]),
                td_sell=int(self.dpm.td_sell[j]),
                td_buy=int(self.dpm.td_buy[j]),
                escape_type=str(esc_res["escape_type"]) if esc_res else "",
                escape_label=str(esc_res["label"]) if esc_res else "",
                escape_score=int(esc_res["score"]) if esc_res else 0,
                escape_reason=str(esc_res["reason_cn"]) if esc_res else "",
                triggered_variants=triggered,
                audit_gates=audit_gates,
                ecology_handoff=eco_hit,
                fresh=bool(valid_mask[j]),
            )

        if ts_i > self.last_ts_sec:
            self.last_ts_sec = ts_i

        frame = CryptoV3FrameResult(
            ts_sec=ts_i,
            utc_day=utc_day,
            hhmm_str=hhmm_str,
            slot_idx=utc_mins,
            wave_phase=wave_phase,
            wave_label=wave_label,
            mkt_up_ratio=water.mkt_up_ratio,
            mkt_avg_dp=water.mkt_avg_dp,
            mkt_med_dp=water.mkt_med_dp,
            mkt_water_vr=water.mkt_water_vr,
            mkt_water_accel=water.mkt_water_accel,
            mkt_cum_quote_vol=water.mkt_cum_amt,
            sector_summaries=sector_summaries,
            ecology_events=eco_events,
            symbol_states=sym_states,
            is_warmup=is_warmup,
            local_hhmm_str=format_local_hhmm(ts_i),
        )
        self.last_frame = frame
        return frame

    @staticmethod
    def _classify_crypto_wave_phase(
        up_ratio: float, med_dp: float, water_vr: float, water_accel: float
    ) -> str:
        """按 24h 均匀成交基线判定 5 态潮汐波次。"""
        if up_ratio >= 58.0 and med_dp >= 0.4 and water_vr >= 1.10:
            return TIDE_WAVE_FLOOD_STRONG
        if up_ratio >= 56.0 and med_dp >= 0.2 and water_vr < 0.90:
            return TIDE_WAVE_DRY_FLOOD
        if up_ratio <= 38.0 and med_dp <= -0.4 and (water_vr >= 1.08 or water_accel >= 0.10):
            return TIDE_WAVE_PANIC_EBB
        if up_ratio <= 42.0 and (water_vr <= 0.95 or water_accel <= -0.05):
            return TIDE_WAVE_DRY_EBB_TAIL
        return TIDE_WAVE_CHOP


def _format_kline_label(ts_sec: int, mode: str) -> str:
    dt_utc = datetime.datetime.fromtimestamp(int(ts_sec), tz=datetime.timezone.utc)
    if mode == "month":
        return dt_utc.strftime("%Y-%m")
    if mode in ("week", "day"):
        return dt_utc.strftime("%y-%m-%d")
    return format_local_dt(ts_sec, "%m-%d %H:%M")


def _map_trades_to_ts(
    sym: str,
    ts_list: List[int],
    prices: List[float],
    trades: Optional[Sequence[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    chart_signals: List[Dict[str, Any]] = []
    n = len(ts_list)
    if not trades or n == 0:
        return chart_signals
    ts_np = np.array(ts_list, dtype=np.int64)
    for tr in trades:
        if str(tr.get("symbol", "")).upper() != sym:
            continue
        tr_ts = int(tr.get("ts_sec", 0) or 0)
        if tr_ts < ts_list[0] - 86400 or tr_ts > ts_list[-1] + 86400 * 35:
            continue
        idx = int(np.searchsorted(ts_np, tr_ts))
        idx = max(0, min(n - 1, idx))
        side = str(tr.get("side", "")).upper()
        rule = str(tr.get("rule_id", ""))
        px_tr = float(tr.get("price", prices[idx]) or prices[idx])
        if side == "BUY":
            chart_signals.append({
                "idx": idx,
                "price": px_tr,
                "kind": "BUY_SIM",
                "label": f"买 {format_crypto_price(px_tr)}",
                "reason": str(tr.get("reason", "自动模拟开仓")),
            })
        elif "TP1" in rule:
            chart_signals.append({
                "idx": idx,
                "price": px_tr,
                "kind": "SELL_S1",
                "label": "止盈1/2",
                "reason": str(tr.get("reason", "TP1减半")),
            })
        else:
            chart_signals.append({
                "idx": idx,
                "price": px_tr,
                "kind": "SELL_S2",
                "label": "平仓",
                "reason": str(tr.get("reason", "模拟平仓")),
            })
    return chart_signals


def _build_causal_daily_positioning_map(d1_arr: np.ndarray, utc_days: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """严格因果计算每个 UTC 日开盘前已知的日线定位字典（仅用 < d_s 的已完成日线）。"""
    out: Dict[str, Dict[str, Any]] = {}
    if d1_arr is None or len(d1_arr) == 0:
        return out
    all_days = [ts_to_utc_day(int(ts)) for ts in d1_arr["ts_sec"]]
    closes_all = d1_arr["close"].astype(np.float64)
    vols_all = np.maximum(0.0, d1_arr["volume"].astype(np.float64))
    qvs_raw = d1_arr["quote_vol"].astype(np.float64)
    qvs_all = np.where(qvs_raw > 0.0, qvs_raw, closes_all * vols_all)
    for d_s in sorted(set(utc_days)):
        keep = [i for i, dd in enumerate(all_days) if dd < d_s]
        if not keep:
            continue
        cv = closes_all[keep]
        vv = vols_all[keep]
        qv = qvs_all[keep]
        if len(cv) == 0 or cv[-1] <= 0.0:
            continue
        m5 = float(np.mean(cv[-5:]))
        m10 = float(np.mean(cv[-10:]))
        m20 = float(np.mean(cv[-20:]))
        b20 = ((float(cv[-1]) / m20 - 1.0) * 100.0) if m20 > 0.0 else 0.0
        ma_spr = ((max(m5, m10, m20) - min(m5, m10, m20)) / m20 * 100.0) if m20 > 0.0 else 99.0
        m20_slp = 0.0
        if len(cv) >= 25:
            m20_p5 = float(np.mean(cv[-25:-5]))
            if m20_p5 > 0.0:
                m20_slp = (m20 / m20_p5 - 1.0) * 100.0
        td_buy, td_sell = _compute_td_counts_vec(cv.reshape(-1, 1))
        tdb = int(td_buy[0])
        tds = int(td_sell[0])
        zone = "LOW_REVERSAL" if (b20 <= -3.5 or tdb >= 5) else ("HIGH_EXHAUSTION" if b20 > 8.5 else "MID_TREND")
        out[d_s] = {
            "td_buy": tdb,
            "td_sell": tds,
            "bias20_prev_pct": b20,
            "ma_spread_pct": ma_spr,
            "ma20_slope_5d_pct": m20_slp,
            "ma5_prev": m5,
            "ma10_prev": m10,
            "ma20_prev": m20,
            "prev_close": float(cv[-1]),
            "avg_vol_5d": float(np.mean(vv[-5:])) if len(vv) >= 1 else 0.0,
            "avg_amt_5d": float(np.mean(qv[-5:])) if len(qv) >= 1 else 0.0,
            "zone": zone,
        }
    return out


def simulate_crypto_vwap_wave_signals(
    ts_list: Sequence[int],
    dates: Sequence[str],
    hhmms: Sequence[str],
    prices: Sequence[float],
    vwaps: Sequence[float],
    v3_curve: Sequence[float],
    v5_curve: Sequence[float],
    v20_curve: Sequence[float],
    obvs: Sequence[float],
    maobvs: Sequence[float],
    bar_resolution: str = "1m",
    *,
    highs: Optional[Sequence[float]] = None,
    lows: Optional[Sequence[float]] = None,
    volumes: Optional[Sequence[float]] = None,
    quote_vols: Optional[Sequence[float]] = None,
    daily_positioning_by_day: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """
    100% 回归 ATS 原版 `detect_pendulum_escape_bar()` + `is_strong_uptrend_pullback_shield()`
    的严格因果 24×7 T+0 波段标注引擎（高阈值、按日限频、平仓跨日冷却，杜绝高频刷屏）。
    """
    n = len(prices)
    signals: List[Dict[str, Any]] = []
    trend_arrows: List[Dict[str, Any]] = []
    if n < 10:
        return signals, trend_arrows, {"count": 0, "win_count": 0, "win_rate_pct": 0.0, "avg_pnl_pct": 0.0}

    is_15m = str(bar_resolution) == "15m"
    break_confirm = 4 if is_15m else 8
    slope_lb = 4 if is_15m else 10
    pos_map = daily_positioning_by_day or {}

    day_order: List[str] = []
    day_bars_total: Dict[str, int] = {}
    for d_s in dates:
        if d_s not in day_bars_total:
            day_order.append(d_s)
            day_bars_total[d_s] = 0
        day_bars_total[d_s] += 1
    day_idx_map = {d: idx for idx, d in enumerate(day_order)}
    expected_bars_per_day = 96 if is_15m else 1440

    state = "FLAT"  # FLAT | LONG | REDUCED
    entry_px = 0.0
    stop_px = 0.0
    peak_px = 0.0
    peak_idx = -1
    entry_idx = -1
    cooldown_until_day_idx = -99
    wave_emitted_reject = False
    wave_emitted_s1 = False

    scan_day = ""
    day_start_idx = 0
    day_high = 0.0
    day_low = 0.0
    day_cum_amt = 0.0
    day_emitted_buy = False
    reject_state = "ABOVE"
    below_arm = 0
    above_rec = 0
    reb_peak = 0.0
    day_reject_cnt = 0
    below_vw_v3_run = 0
    below_vw_run = 0
    closed_pnls: List[float] = []

    for i in range(n):
        d_s = dates[i]
        d_idx = day_idx_map.get(d_s, 0)
        px = float(prices[i])
        hi = float(highs[i]) if (highs is not None and i < len(highs)) else px
        lo = float(lows[i]) if (lows is not None and i < len(lows)) else px
        vv = max(0.0, float(volumes[i])) if (volumes is not None and i < len(volumes)) else 0.0
        qv = max(0.0, float(quote_vols[i])) if (quote_vols is not None and i < len(quote_vols)) else (px * vv)
        vw = float(vwaps[i]) if i < len(vwaps) else px
        v3 = float(v3_curve[i]) if i < len(v3_curve) else vw
        v5 = float(v5_curve[i]) if i < len(v5_curve) else vw
        v20 = float(v20_curve[i]) if i < len(v20_curve) else vw
        obv = float(obvs[i]) if i < len(obvs) else 0.0
        maobv = float(maobvs[i]) if i < len(maobvs) else 0.0

        if d_s != scan_day:
            scan_day = d_s
            day_start_idx = i
            day_high = max(hi, px)
            day_low = min(lo, px) if lo > 0.0 else px
            day_cum_amt = 0.0
            day_emitted_buy = False
            reject_state = "ABOVE"
            below_arm = 0
            above_rec = 0
            reb_peak = 0.0
            day_reject_cnt = 0
            below_vw_v3_run = 0
            below_vw_run = 0
        else:
            day_high = max(day_high, hi, px)
            if lo > 0.0:
                day_low = min(day_low, lo, px)
        day_cum_amt += qv

        if px <= 0.0 or vw <= 0.0:
            continue

        lb = max(day_start_idx, i - slope_lb)
        vw_slope_pct = ((vw - float(vwaps[lb])) / float(vwaps[lb]) * 100.0) if float(vwaps[lb]) > 0.0 else 0.0
        d_info = pos_map.get(d_s) or {}
        prev_close = float(d_info.get("prev_close", 0.0) or 0.0)
        avg_amt_5d = float(d_info.get("avg_amt_5d", 0.0) or 0.0)
        frac = max(0.10, min(1.0, (i - day_start_idx + 1) / float(expected_bars_per_day)))
        vol_ratio = (day_cum_amt / frac / avg_amt_5d) if (avg_amt_5d > 0.0 and day_cum_amt > 0.0) else 1.0
        local_dt_s = format_local_dt(int(ts_list[i]), "%m-%d %H:%M") if i < len(ts_list) else f"{d_s} {hhmms[i]}"

        if state == "FLAT":
            if not day_emitted_buy and d_idx >= cooldown_until_day_idx:
                esc = detect_pendulum_escape_bar(
                    price=px,
                    day_high=day_high,
                    day_low=day_low,
                    vw=vw,
                    v3=v3,
                    v5=v5,
                    v20=v20,
                    vw_slope_pct=vw_slope_pct,
                    obv=obv,
                    maobv=maobv,
                    hhmm="14:30",  # 24x7 仅解除 A 股尾盘钟点限制，完整保留全部 V3 逃逸硬门槛
                    vol_ratio=vol_ratio,
                    d_info=d_info,
                    allow_intraday_strong=True,
                )
                if esc is not None:
                    day_emitted_buy = True
                    state = "LONG"
                    entry_idx = i
                    entry_px = px
                    stop_px = px * 0.965
                    peak_px = max(hi, px)
                    peak_idx = i
                    wave_emitted_reject = False
                    wave_emitted_s1 = False
                    signals.append({
                        "idx": i,
                        "price": px,
                        "kind": "BUY_SIG",
                        "label": str(esc["label"]),
                        "reason": f"{local_dt_s} {esc['title']}({esc['score']}分): {esc['reason_cn']}",
                        "synthetic": True,
                    })
            continue

        # ── 持仓期 (LONG / REDUCED) ──
        if hi >= peak_px:
            peak_px = hi
            peak_idx = i
        pnl_pct = ((px / entry_px - 1.0) * 100.0) if entry_px > 0.0 else 0.0
        shield = is_strong_uptrend_pullback_shield(
            price=px, vw=vw, v3=v3, prev_close=prev_close,
            vw_slope_pct=vw_slope_pct, obv=obv, maobv=maobv,
        )

        # 1. 硬止损（护盾绝不放宽）
        if px <= stop_px:
            closed_pnls.append(pnl_pct)
            signals.append({
                "idx": i,
                "price": px,
                "kind": "SELL_S2",
                "label": "清仓",
                "reason": f"{local_dt_s} 触及硬止损 ({pnl_pct:+.2f}%)",
                "synthetic": True,
            })
            if peak_idx >= entry_idx and i > peak_idx and px < peak_px * 0.985:
                trend_arrows.append({"idx0": peak_idx, "px0": peak_px, "idx1": i, "px1": px})
            state = "FLAT"
            cooldown_until_day_idx = d_idx + 1
            entry_px = 0.0
            continue

        # 2. TP1 +4.5% 减半并上移保本
        if state == "LONG" and px >= entry_px * 1.045:
            state = "REDUCED"
            stop_px = max(stop_px, entry_px * 1.003)
            wave_emitted_s1 = True
            signals.append({
                "idx": i,
                "price": px,
                "kind": "SELL_S1",
                "label": "减1/2",
                "reason": f"{local_dt_s} 触及TP1 +4.5% ({pnl_pct:+.2f}%)，上移保本",
                "synthetic": True,
            })
            continue

        # 3. 弱势反抽 VWAP 受阻（与 ATS pendulum_escape.py 状态机一致）
        if state == "LONG" and not shield:
            if reject_state == "ABOVE":
                if px < vw * 0.9985:
                    below_arm += 1
                    if below_arm >= 2:
                        reject_state = "BELOW_ARMED"
                else:
                    below_arm = 0
            elif reject_state == "BELOW_ARMED":
                if px >= vw * 0.9975:
                    reject_state = "TOUCHING"
                    reb_peak = max(hi, px)
                    above_rec = 1 if px >= vw * 1.0025 else 0
            elif reject_state == "TOUCHING":
                if px >= vw * 1.0025:
                    above_rec += 1
                    if above_rec >= 3:
                        reject_state = "ABOVE"
                        below_arm = 0
                else:
                    above_rec = 0
                reb_peak = max(reb_peak, hi, px)
                weak_ctx = (vw_slope_pct <= 0.02) or (obv < maobv)
                if weak_ctx and px < reb_peak * 0.9970 and px < vw * 0.9985:
                    day_reject_cnt += 1
                    reject_state = "BELOW_ARMED"
                    if day_reject_cnt == 1 and not wave_emitted_reject:
                        wave_emitted_reject = True
                        signals.append({
                            "idx": i,
                            "price": reb_peak,
                            "kind": "REJECT",
                            "label": "阻",
                            "reason": f"{local_dt_s} 反抽VWAP受阻回落 ({pnl_pct:+.2f}%)",
                            "synthetic": True,
                        })
                    elif day_reject_cnt >= 2 and not wave_emitted_s1:
                        wave_emitted_s1 = True
                        state = "REDUCED"
                        signals.append({
                            "idx": i,
                            "price": px,
                            "kind": "SELL_S1",
                            "label": "减1/2",
                            "reason": f"{local_dt_s} 反抽VWAP受阻第{day_reject_cnt}次，减半 ({pnl_pct:+.2f}%)",
                            "synthetic": True,
                        })
                        continue

        # 4. 连续破 VW+3V 且 OBV 走弱清仓
        below_vw_run = below_vw_run + 1 if px < vw * 0.9985 else 0
        below_vw_v3_run = (
            below_vw_v3_run + 1
            if (not shield and px < vw * 0.9985 and v3 > 0.0 and px < v3 * 0.9985)
            else 0
        )
        if (below_vw_v3_run >= break_confirm and obv < maobv) or (
            state == "REDUCED" and not shield and below_vw_run >= break_confirm + 2 and obv < maobv
        ):
            closed_pnls.append(pnl_pct)
            signals.append({
                "idx": i,
                "price": px,
                "kind": "SELL_S2",
                "label": "清仓",
                "reason": f"{local_dt_s} 连续失守VW/3V且OBV走弱 ({pnl_pct:+.2f}%)",
                "synthetic": True,
            })
            if peak_idx >= entry_idx and i > peak_idx and px < peak_px * 0.985:
                trend_arrows.append({"idx0": peak_idx, "px0": peak_px, "idx1": i, "px1": px})
            state = "FLAT"
            cooldown_until_day_idx = d_idx + 1
            entry_px = 0.0

    cnt = len(closed_pnls)
    wins = sum(1 for x in closed_pnls if x > 0.0)
    summary = {
        "count": cnt,
        "win_count": wins,
        "win_rate_pct": round((wins / cnt) * 100.0, 1) if cnt > 0 else 0.0,
        "avg_pnl_pct": round(sum(closed_pnls) / cnt, 2) if cnt > 0 else 0.0,
    }
    return signals, trend_arrows, summary


def build_crypto_chart_payload(
    symbol: str,
    store: Any,
    symbol_state: Optional[CryptoSymbolSignalState] = None,
    *,
    cost_price: float = 0.0,
    stop_price: float = 0.0,
    trades: Optional[Sequence[Dict[str, Any]]] = None,
    period_mode: str = "3d",
) -> Dict[str, Any]:
    """
    构建双击跟单策略视图所需的多日分时或全周期 K 线绘图数据（严格因果）。
    支持 period_mode:
      - 多日分时结构: "1d" | "3d" | "5d" | "10d" | "20d"
      - 多周期 K 线:  "15m" | "1h" | "4h" | "day" | "week" | "month"
    """
    from crypto_tide_v3.data_feed import merge_bars
    from crypto_tide_v3.storage import resample_bars

    sym = str(symbol or "").strip().upper()
    mode = str(period_mode or "3d").strip()
    if mode not in ("1d", "3d", "5d", "10d", "20d", "15m", "1h", "4h", "day", "week", "month"):
        mode = mode.lower()

    # ── 分支 A: 多周期 K 线模式 (15m / 1h / 4h / D / W / M) ──
    kline_iv_map = {
        "15m": "15m",
        "1h": "1h",
        "4h": "4h",
        "day": "1d",
        "week": "1w",
        "month": "1M",
    }
    if mode in kline_iv_map:
        iv = kline_iv_map[mode]
        arr = store.get_interval_bars(iv, sym) if hasattr(store, "get_interval_bars") else store.get_1d_bars(sym)

        # 本地缓存不足时按严格因果即时重采样兜底，确保离线/切周期秒显
        if mode in ("15m", "1h", "4h") and len(arr) < 12:
            raw_1m = store.get_1m_bars(sym)
            if len(raw_1m) > 0:
                syn = resample_bars(raw_1m, iv)
                arr = merge_bars(arr, syn) if len(arr) > 0 else syn
        elif mode == "week" and len(arr) < 12:
            raw_1d = store.get_1d_bars(sym)
            if len(raw_1d) > 0:
                syn = resample_bars(raw_1d, "1w")
                arr = merge_bars(arr, syn) if len(arr) > 0 else syn
        elif mode == "month" and len(arr) < 6:
            raw_1d = store.get_1d_bars(sym)
            if len(raw_1d) > 0:
                syn = resample_bars(raw_1d, "1M")
                arr = merge_bars(arr, syn) if len(arr) > 0 else syn

        if len(arr) == 0:
            return {
                "chart_mode": "kline",
                "period_mode": mode,
                "interval": iv,
                "symbol": sym,
                "name": get_crypto_name(sym),
                "bars": [],
                "prices": [],
            }

        if len(arr) > 600:
            arr = arr[-600:]

        bars_list = []
        ts_list: List[int] = []
        closes = arr["close"].astype(np.float64)
        ma5_list, ma10_list, ma20_list, ma60_list = [], [], [], []
        obvs, maobvs = [], []
        obv_val = 0.0
        obv_q: Deque[float] = collections.deque(maxlen=30)
        prev_c = 0.0

        for i in range(len(arr)):
            ts_i = int(arr[i]["ts_sec"])
            c = float(arr[i]["close"])
            v = max(0.0, float(arr[i]["volume"]))
            ma5_list.append(float(np.mean(closes[max(0, i - 4):i + 1])))
            ma10_list.append(float(np.mean(closes[max(0, i - 9):i + 1])))
            ma20_list.append(float(np.mean(closes[max(0, i - 19):i + 1])))
            ma60_list.append(float(np.mean(closes[max(0, i - 59):i + 1])))
            if prev_c > 0.0:
                if c > prev_c:
                    obv_val += v
                elif c < prev_c:
                    obv_val -= v
            prev_c = c
            obv_q.append(obv_val)
            obvs.append(obv_val)
            maobvs.append(float(sum(obv_q) / len(obv_q)))
            ts_list.append(ts_i)
            bars_list.append({
                "ts_sec": ts_i,
                "date": _format_kline_label(ts_i, mode),
                "open": float(arr[i]["open"]),
                "high": float(arr[i]["high"]),
                "low": float(arr[i]["low"]),
                "close": c,
                "volume": v,
            })

        prices_k = [b["close"] for b in bars_list]
        return {
            "chart_mode": "kline",
            "period_mode": mode,
            "interval": iv,
            "symbol": sym,
            "name": get_crypto_name(sym),
            "ts_sec": ts_list,
            "bars": bars_list,
            "prices": prices_k,
            "ma5": ma5_list,
            "ma10": ma10_list,
            "ma20": ma20_list,
            "ma60": ma60_list,
            "obvs": obvs,
            "maobvs": maobvs,
            "chart_signals": _map_trades_to_ts(sym, ts_list, prices_k, trades),
            "trigger_break_px": symbol_state.trigger_break_px if symbol_state else 0.0,
            "stop_px": stop_price or (symbol_state.stop_px if symbol_state else 0.0),
            "tp1_px": symbol_state.tp1_px if symbol_state else 0.0,
            "cost_price": cost_price,
        }

    # ── 分支 B: 多日分时结构模式 (1d / 3d / 5d / 10d / 20d) ──
    days_map = {"1d": 1, "3d": 3, "5d": 5, "10d": 10, "20d": 20}
    max_days = days_map.get(mode, 3)
    arr_1m = store.get_1m_bars(sym, max_days=max_days)
    bar_resolution = "1m"

    # 对 10d / 20d 或本地 1m 覆盖天数不足时，自动融合 15m 历史分时构建完整多日分时结构
    arr = arr_1m
    avail_days_1m = len({ts_to_utc_day(int(ts)) for ts in arr_1m["ts_sec"]}) if len(arr_1m) > 0 else 0
    if (max_days >= 10 or avail_days_1m < max_days) and hasattr(store, "get_interval_bars"):
        arr_15m = store.get_interval_bars("15m", sym)
        if len(arr_15m) > 0:
            tail_1m_as_15m = resample_bars(arr_1m, "15m") if len(arr_1m) > 0 else arr_1m
            merged = merge_bars(arr_15m, tail_1m_as_15m) if len(tail_1m_as_15m) > 0 else arr_15m
            if len(merged) > 0:
                last_day_str = ts_to_utc_day(int(merged["ts_sec"][-1]))
                cutoff_dt = datetime.datetime.strptime(last_day_str, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc) - datetime.timedelta(days=max_days - 1)
                merged = merged[merged["ts_sec"] >= int(cutoff_dt.timestamp())]
                merged_days = len({ts_to_utc_day(int(ts)) for ts in merged["ts_sec"]})
                if merged_days > avail_days_1m or len(arr_1m) == 0:
                    arr = np.ascontiguousarray(merged)
                    bar_resolution = "15m"

    if len(arr) == 0:
        return {"chart_mode": mode, "period_mode": mode, "bar_resolution": bar_resolution, "symbol": sym, "name": get_crypto_name(sym), "prices": []}

    # 若 bar 过多，适度按等距抽样至 <= 1920 点保障原生 QPainter < 12ms 极速重绘
    if len(arr) > 1920:
        stride = max(2, int(math.ceil(len(arr) / 1920.0)))
        arr = arr[::stride]

    n = len(arr)
    prices: List[float] = []
    vwaps: List[float] = []
    v3_curve: List[float] = []
    v5_curve: List[float] = []
    v20_curve: List[float] = []
    volumes: List[float] = []
    obvs: List[float] = []
    maobvs: List[float] = []
    dates: List[str] = []
    hhmms: List[str] = []
    ts_list = []
    day_boxes: List[Tuple[int, int, str, float, float]] = []

    d1_arr = store.get_1d_bars(sym)
    day_pv: Dict[str, Tuple[float, float]] = {}
    for i in range(len(d1_arr)):
        ds = ts_to_utc_day(int(d1_arr[i]["ts_sec"]))
        vv = float(d1_arr[i]["volume"])
        qq = float(d1_arr[i]["quote_vol"])
        if qq <= 0.0:
            qq = float(d1_arr[i]["close"]) * vv
        if vv > 0.0:
            day_pv[ds] = (qq, vv)

    cur_d = ""
    s_idx = 0
    d_hi = 0.0
    d_lo = 0.0
    d_cum_a = 0.0
    d_cum_v = 0.0
    obv_val = 0.0
    obv_q: Deque[float] = collections.deque(maxlen=30)
    prev_c = 0.0
    prior_pv: Dict[int, Tuple[float, float]] = {}

    for i in range(n):
        ts_i = int(arr[i]["ts_sec"])
        d_s = ts_to_utc_day(ts_i)
        _hi, hhmm_s, _m = _utc_hhmm_and_mins(ts_i)
        c = float(arr[i]["close"])
        h = float(arr[i]["high"])
        l = float(arr[i]["low"])
        v = max(0.0, float(arr[i]["volume"]))
        q = max(0.0, float(arr[i]["quote_vol"]))
        if q <= 0.0:
            q = c * v

        if d_s != cur_d:
            if i > 0:
                day_boxes.append((s_idx, i - 1, cur_d, d_hi, d_lo))
            cur_d = d_s
            s_idx = i
            d_hi = max(h, c)
            d_lo = min(l, c) if l > 0.0 else c
            d_cum_a = 0.0
            d_cum_v = 0.0
            prev_days = sorted(dd for dd in day_pv.keys() if dd < cur_d)
            prior_pv = {}
            for k_prev in (2, 4, 19):
                sub = prev_days[-k_prev:]
                prior_pv[k_prev] = (sum(day_pv[dd][0] for dd in sub), sum(day_pv[dd][1] for dd in sub))
        else:
            d_hi = max(d_hi, h, c)
            d_lo = min(d_lo, l if l > 0.0 else c, c)

        d_cum_a += q
        d_cum_v += v
        vw = (d_cum_a / d_cum_v) if d_cum_v > 0.0 else c

        if prev_c > 0.0:
            if c > prev_c:
                obv_val += v
            elif c < prev_c:
                obv_val -= v
        prev_c = c
        obv_q.append(obv_val)

        ts_list.append(ts_i)
        dates.append(d_s)
        hhmms.append(hhmm_s)
        prices.append(c)
        vwaps.append(vw)
        volumes.append(v)
        obvs.append(obv_val)
        maobvs.append(float(sum(obv_q) / len(obv_q)))

        for target, kp in ((v3_curve, 2), (v5_curve, 4), (v20_curve, 19)):
            hpv, hv = prior_pv.get(kp, (0.0, 0.0))
            tv = hv + d_cum_v
            target.append((hpv + d_cum_a) / tv if tv > 0.0 else vw)

    if n > 0:
        day_boxes.append((s_idx, n - 1, cur_d, d_hi, d_lo))

    highs_l = [float(arr[i]["high"]) for i in range(n)]
    lows_l = [float(arr[i]["low"]) for i in range(n)]
    qvs_l = [
        float(arr[i]["quote_vol"]) if float(arr[i]["quote_vol"]) > 0.0 else float(arr[i]["close"]) * max(0.0, float(arr[i]["volume"]))
        for i in range(n)
    ]
    local_dates = [format_local_date(ts_i) for ts_i in ts_list]
    local_hhmms = [format_local_hhmm(ts_i) for ts_i in ts_list]
    daily_pos_map = _build_causal_daily_positioning_map(d1_arr, dates)

    real_signals = _map_trades_to_ts(sym, ts_list, prices, trades)
    sim_signals, trend_arrows, escape_summary = simulate_crypto_vwap_wave_signals(
        ts_list, dates, hhmms, prices, vwaps, v3_curve, v5_curve, v20_curve, obvs, maobvs,
        bar_resolution=bar_resolution,
        highs=highs_l,
        lows=lows_l,
        volumes=volumes,
        quote_vols=qvs_l,
        daily_positioning_by_day=daily_pos_map,
    )
    real_idx_set = {int(s.get("idx", -1)) for s in real_signals}
    merged_signals = list(real_signals)
    for ss in sim_signals:
        si = int(ss.get("idx", -1))
        if any(abs(si - ri) <= 3 for ri in real_idx_set):
            continue
        merged_signals.append(ss)
    merged_signals.sort(key=lambda x: int(x.get("idx", 0)))

    return {
        "chart_mode": mode,
        "period_mode": mode,
        "bar_resolution": bar_resolution,
        "days_count": len(day_boxes),
        "actual_days": len(day_boxes),
        "symbol": sym,
        "name": get_crypto_name(sym),
        "tz_label": get_local_tz_label(),
        "ts_sec": ts_list,
        "prices": prices,
        "vwaps": vwaps,
        "v3_curve": v3_curve,
        "v5_curve": v5_curve,
        "v20_curve": v20_curve,
        "volumes": volumes,
        "obvs": obvs,
        "maobvs": maobvs,
        "dates": dates,
        "hhmms": hhmms,
        "local_dates": local_dates,
        "local_hhmms": local_hhmms,
        "day_boxes": day_boxes,
        "chart_signals": merged_signals,
        "trend_arrows": trend_arrows,
        "escape_summary": escape_summary,
        "trigger_break_px": symbol_state.trigger_break_px if symbol_state else 0.0,
        "stop_px": stop_price or (symbol_state.stop_px if symbol_state else 0.0),
        "tp1_px": symbol_state.tp1_px if symbol_state else 0.0,
        "cost_price": cost_price,
    }
