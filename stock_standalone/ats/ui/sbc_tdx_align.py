# -*- coding: utf-8 -*-
"""
ats/ui/sbc_tdx_align.py
-----------------------
SBC 走势图「对齐 TDX」纯计算与配置归一化模块：
- 对齐通达信 GG 多日分时视角：H（当日最高价）、bar-by-bar 滚动 3V / 5V / 10V / 20V 均价线；
- 支持趋势线（连续滚动曲线 + 末端线性斜率虚线延展 + 趋势方向箭头 ↑/↓/→）；
- 支持单位自校准（股/手、元/百元/万元），确保历史日线与分钟级累计量额量纲严格一致；
- 纯内存向量化计算，零阻塞 I/O。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

TDX_ALIGN_LINE_KEYS: Tuple[str, ...] = ("H", "3V", "5V", "10V", "20V")
TDX_ALIGN_VWAP_WINDOWS: Tuple[Tuple[str, int], ...] = (
    ("3V", 3),
    ("5V", 5),
    ("10V", 10),
    ("20V", 20),
)
TDX_ALIGN_COLORS: Dict[str, str] = {
    "H": "#FF4444",
    "3V": "#FF4FD8",
    "5V": "#F8FAFC",
    "10V": "#FACC15",
    "20V": "#22C55E",
}
TDX_ALIGN_LABELS: Dict[str, str] = {
    "H": "H (当日最高)",
    "3V": "3V (3日均价)",
    "5V": "5V (5日均价)",
    "10V": "10V (10日均价)",
    "20V": "20V (20日均价)",
}
TDX_ALIGN_WIDTHS: Dict[str, float] = {
    "H": 1.2,
    "3V": 1.6,
    "5V": 1.5,
    "10V": 1.5,
    "20V": 1.8,
}
DEFAULT_TDX_ALIGN_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "lines": {
        "H": True,
        "3V": True,
        "5V": True,
        "10V": True,
        "20V": True,
    },
    "show_trend": True,
}


def normalize_tdx_align_config(raw: Any) -> Dict[str, Any]:
    """容错归一化对齐 TDX 配置，始终返回独立的规范字典。"""
    if not isinstance(raw, dict):
        return {
            "enabled": bool(DEFAULT_TDX_ALIGN_CONFIG["enabled"]),
            "lines": dict(DEFAULT_TDX_ALIGN_CONFIG["lines"]),
            "show_trend": bool(DEFAULT_TDX_ALIGN_CONFIG["show_trend"]),
        }
    enabled_raw = raw.get("enabled", DEFAULT_TDX_ALIGN_CONFIG["enabled"])
    show_trend_raw = raw.get("show_trend", DEFAULT_TDX_ALIGN_CONFIG["show_trend"])
    lines_raw = raw.get("lines")
    lines: Dict[str, bool] = {}
    for key in TDX_ALIGN_LINE_KEYS:
        if isinstance(lines_raw, dict) and key in lines_raw:
            lines[key] = bool(lines_raw[key])
        else:
            lines[key] = bool(DEFAULT_TDX_ALIGN_CONFIG["lines"][key])
    return {
        "enabled": bool(enabled_raw),
        "lines": lines,
        "show_trend": bool(show_trend_raw),
    }


@dataclass
class TdxAlignOverlayData:
    """对齐 TDX 叠加层计算结果。"""

    curves: Dict[str, np.ndarray]
    latest_values: Dict[str, float]
    slopes: Dict[str, str]
    slope_per_bar: Dict[str, float]
    latest_day_start_idx: int
    today_high: float
    is_kline: bool = False


def _calibrate_amount_to_yuan_and_shares(
    closes: np.ndarray,
    vols: np.ndarray,
    amts: np.ndarray,
    has_amount: bool,
    is_index: bool,
) -> Tuple[np.ndarray, np.ndarray]:
    """统一量额量纲至 (元, 股)；指数模式下用 close * vol 作为代理成交额。"""
    c = np.where(np.isfinite(closes) & (closes > 0.0), closes, 0.0)
    v = np.where(np.isfinite(vols) & (vols > 0.0), vols, 0.0)
    if is_index:
        return c * v, v

    a = np.where(np.isfinite(amts) & (amts > 0.0), amts, 0.0)
    if not has_amount:
        return c * v, v

    valid = (c > 0.0) & (v > 0.0) & (a > 0.0)
    if not np.any(valid):
        return c * v, v

    sample_ratio = float(np.median(a[valid] / v[valid]))
    sample_c = float(np.median(c[valid]))
    if sample_c <= 0.0:
        return a, v

    if 0.2 * sample_c <= sample_ratio <= 5.0 * sample_c:
        return a, v
    if 0.2 * sample_c <= sample_ratio / 100.0 <= 5.0 * sample_c:
        # vol 为手（100 股），amount 为元
        return a, v * 100.0
    if 0.2 * sample_c <= sample_ratio * 100.0 <= 5.0 * sample_c:
        return a * 100.0, v
    if 0.2 * sample_c <= sample_ratio * 10000.0 <= 5.0 * sample_c:
        return a * 10000.0, v
    return a, v


def _extract_date_strings(df: pd.DataFrame) -> np.ndarray:
    """提取每行 YYYY-MM-DD 日期字符串数组；无日期时统一归为 '0000-00-00'。"""
    n = len(df)
    if n == 0:
        return np.array([], dtype=object)

    raw_series: Optional[pd.Series] = None
    if "date" in df.columns:
        raw_series = df["date"].astype(str)
    elif "datetime" in df.columns:
        raw_series = df["datetime"].astype(str)
    else:
        idx_str = df.index.astype(str)
        if len(idx_str) > 0:
            sample = str(idx_str[-1]).strip()
            if len(sample) >= 10 and sample[:4].isdigit() and sample[4] == "-":
                raw_series = pd.Series(idx_str, index=df.index)

    if raw_series is None:
        return np.full(n, "0000-00-00", dtype=object)

    dates = raw_series.str.strip().str.split().str[0].str[:10].to_numpy(dtype=object)
    cleaned = np.empty(n, dtype=object)
    for i, d in enumerate(dates):
        ds = str(d or "").strip()
        if len(ds) >= 10 and ds[:4].isdigit() and ds[4] == "-":
            cleaned[i] = ds[:10]
        elif len(ds) == 8 and ds.isdigit():
            cleaned[i] = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}"
        else:
            cleaned[i] = "0000-00-00"
    return cleaned


def extract_daily_pv_history(
    df_day: Optional[pd.DataFrame],
    is_index: bool = False,
) -> Tuple[Tuple[str, float, float], ...]:
    """从日线 DataFrame 提取最近 45 个交易日 (date_str, amount_yuan, vol_shares) 不可变元组。"""
    if df_day is None or df_day.empty:
        return ()
    if "close" not in df_day.columns:
        return ()

    date_strs = _extract_date_strings(df_day)
    closes = pd.to_numeric(df_day["close"], errors="coerce").to_numpy(dtype=float)

    vol_col = "vol" if "vol" in df_day.columns else ("volume" if "volume" in df_day.columns else None)
    if vol_col is None:
        return ()
    vols_raw = pd.to_numeric(df_day[vol_col], errors="coerce").fillna(0.0).to_numpy(dtype=float)

    has_amt = "amount" in df_day.columns
    amts_raw = (
        pd.to_numeric(df_day["amount"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        if has_amt
        else np.zeros(len(df_day), dtype=float)
    )

    amts, vols = _calibrate_amount_to_yuan_and_shares(closes, vols_raw, amts_raw, has_amt, is_index)

    day_map: Dict[str, Tuple[float, float]] = {}
    for d_s, a_v, v_v in zip(date_strs, amts, vols):
        ds = str(d_s or "")
        if not ds or ds == "0000-00-00":
            continue
        if v_v > 0.0 and a_v > 0.0 and np.isfinite(a_v) and np.isfinite(v_v):
            day_map[ds] = (float(a_v), float(v_v))

    if not day_map:
        return ()
    sorted_days = sorted(day_map.keys())[-45:]
    return tuple((d, day_map[d][0], day_map[d][1]) for d in sorted_days)


def compute_curve_slope(values: np.ndarray, lookback: int = 120) -> Tuple[str, float]:
    """计算曲线末尾 lookback 根 bar 的线性趋势方向 ('↑'/'↓'/'→') 与每 bar 斜率。"""
    arr = np.asarray(values, dtype=float)
    if arr.size < 2:
        return "→", 0.0
    tail = arr[-max(2, int(lookback)):]
    mask = np.isfinite(tail) & (tail > 0.0)
    valid = tail[mask]
    m = valid.size
    if m < 2:
        return "→", 0.0
    mean_val = float(np.mean(valid))
    if mean_val <= 0.0:
        return "→", 0.0

    x = np.arange(m, dtype=float)
    x_mean = (m - 1) * 0.5
    dx = x - x_mean
    denom = float(np.dot(dx, dx))
    if denom > 0.0:
        slope = float(np.dot(dx, valid - mean_val) / denom)
    else:
        slope = float(valid[-1] - valid[0]) / max(1, m - 1)

    rel = (slope * (m - 1)) / mean_val
    if rel > 0.001:
        return "↑", slope
    if rel < -0.001:
        return "↓", slope
    return "→", slope


def _extract_bar_vol_amt(
    df: pd.DataFrame,
    date_strs: np.ndarray,
    closes: np.ndarray,
    is_index: bool,
) -> Tuple[np.ndarray, np.ndarray]:
    """提取每根分钟/K线 bar 的独立成交量（股）与成交额（元）。"""
    n = len(df)
    if n == 0:
        return np.zeros(0, dtype=float), np.zeros(0, dtype=float)

    # 1. 优先使用独立的 bar_vol / bar_amt
    if "bar_vol" in df.columns:
        b_vol = pd.to_numeric(df["bar_vol"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        b_vol = np.maximum(0.0, b_vol)
        has_amt = "bar_amt" in df.columns
        if has_amt:
            b_amt = pd.to_numeric(df["bar_amt"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            b_amt = np.maximum(0.0, b_amt)
        else:
            b_amt = np.zeros(n, dtype=float)
        return _calibrate_amount_to_yuan_and_shares(closes, b_vol, b_amt, has_amt, is_index)

    # 2. 备用：从累计量 vol / volume 按交易日分组差分提取独立 bar 量
    vol_col = "vol" if "vol" in df.columns else ("volume" if "volume" in df.columns else None)
    if vol_col is None:
        return np.zeros(n, dtype=float), np.zeros(n, dtype=float)

    cum_v = pd.to_numeric(df[vol_col], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    b_vol = np.zeros(n, dtype=float)

    amt_col = "bar_amt" if "bar_amt" in df.columns else ("amount" if "amount" in df.columns else None)
    has_cum_amt = amt_col == "amount"
    has_bar_amt = amt_col == "bar_amt"
    b_amt = np.zeros(n, dtype=float)
    cum_a = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0).to_numpy(dtype=float) if has_cum_amt else None
    raw_ba = pd.to_numeric(df["bar_amt"], errors="coerce").fillna(0.0).to_numpy(dtype=float) if has_bar_amt else None

    # 判断是否为单调递增累计量（分时特征）还是独立 bar 量（K线特征）
    s_idx = 0
    while s_idx < n:
        d_cur = date_strs[s_idx]
        e_idx = s_idx + 1
        while e_idx < n and date_strs[e_idx] == d_cur:
            e_idx += 1

        seg_v = cum_v[s_idx:e_idx]
        if len(seg_v) > 1 and np.all(np.diff(seg_v) >= -1e-6) and seg_v[-1] >= seg_v[0] * 1.5 and seg_v[0] >= 0.0:
            diff_v = np.diff(seg_v, prepend=0.0)
            b_vol[s_idx:e_idx] = np.maximum(0.0, diff_v)
            if has_cum_amt and cum_a is not None:
                seg_a = cum_a[s_idx:e_idx]
                diff_a = np.diff(seg_a, prepend=0.0)
                b_amt[s_idx:e_idx] = np.maximum(0.0, diff_a)
            elif has_bar_amt and raw_ba is not None:
                b_amt[s_idx:e_idx] = np.maximum(0.0, raw_ba[s_idx:e_idx])
        else:
            b_vol[s_idx:e_idx] = np.maximum(0.0, seg_v)
            if has_bar_amt and raw_ba is not None:
                b_amt[s_idx:e_idx] = np.maximum(0.0, raw_ba[s_idx:e_idx])
            elif has_cum_amt and cum_a is not None:
                b_amt[s_idx:e_idx] = np.maximum(0.0, cum_a[s_idx:e_idx])
        s_idx = e_idx

    return _calibrate_amount_to_yuan_and_shares(closes, b_vol, b_amt, bool(amt_col), is_index)


def compute_tdx_align_intraday(
    df: pd.DataFrame,
    daily_pv_history: Sequence[Tuple[str, float, float]] = (),
    is_index: bool = False,
) -> Optional[TdxAlignOverlayData]:
    """计算分时/多日分时（以及分钟 K 线）上的 H / 3V / 5V / 10V / 20V 曲线与趋势斜率。"""
    if df is None or df.empty or "close" not in df.columns:
        return None

    n = len(df)
    closes = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    highs = (
        pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        if "high" in df.columns
        else closes.copy()
    )
    vwap_fallback = (
        pd.to_numeric(df["vwap"], errors="coerce").to_numpy(dtype=float)
        if "vwap" in df.columns
        else closes.copy()
    )
    date_strs = _extract_date_strings(df)
    bar_amt, bar_vol = _extract_bar_vol_amt(df, date_strs, closes, is_index=is_index)

    # 分组确定每日连续区间 [s, e)
    day_segments = []
    s_idx = 0
    while s_idx < n:
        d_cur = str(date_strs[s_idx])
        e_idx = s_idx + 1
        while e_idx < n and str(date_strs[e_idx]) == d_cur:
            e_idx += 1
        day_segments.append((s_idx, e_idx, d_cur))
        s_idx = e_idx

    latest_day_start_idx = day_segments[-1][0]
    latest_day_str = day_segments[-1][2]

    # 从 df 汇总每日 (amt, vol)
    df_day_pv: Dict[str, Tuple[float, float]] = {}
    for s_i, e_i, d_s in day_segments:
        tot_a = float(np.nansum(bar_amt[s_i:e_i]))
        tot_v = float(np.nansum(bar_vol[s_i:e_i]))
        if tot_v > 0.0 and tot_a > 0.0:
            prev_a, prev_v = df_day_pv.get(d_s, (0.0, 0.0))
            df_day_pv[d_s] = (prev_a + tot_a, prev_v + tot_v)

    # 合并历史日线 PV，并对重叠历史日检查是否存在 100x (手/股) 量纲差异
    hist_pv_map: Dict[str, Tuple[float, float]] = {}
    if daily_pv_history:
        scale_ratios = []
        for item in daily_pv_history:
            if len(item) < 3:
                continue
            d_s, a_v, v_v = str(item[0])[:10], float(item[1]), float(item[2])
            if not d_s or a_v <= 0.0 or v_v <= 0.0:
                continue
            hist_pv_map[d_s] = (a_v, v_v)
            if d_s != latest_day_str and d_s in df_day_pv:
                df_a, df_v = df_day_pv[d_s]
                if df_v > 0.0:
                    scale_ratios.append(df_v / v_v)
        if scale_ratios:
            med_scale = float(np.median(scale_ratios))
            if 50.0 <= med_scale <= 200.0:
                hist_pv_map = {d: (a, v * 100.0) for d, (a, v) in hist_pv_map.items()}
            elif 0.005 <= med_scale <= 0.02:
                hist_pv_map = {d: (a, v / 100.0) for d, (a, v) in hist_pv_map.items()}

    day_pv_map: Dict[str, Tuple[float, float]] = dict(hist_pv_map)
    for d_s, pair in df_day_pv.items():
        day_pv_map[d_s] = pair

    all_days = sorted(day_pv_map.keys())

    curves: Dict[str, np.ndarray] = {
        key: np.full(n, np.nan, dtype=float) for key, _ in TDX_ALIGN_VWAP_WINDOWS
    }

    # 用历史完整交易日中位 bar 数作为最新（可能盘中未收盘）交易日的基准长度
    completed_lengths = [e_i - s_i for s_i, e_i, _ in day_segments[:-1] if (e_i - s_i) > 1]
    typical_bars = int(np.median(completed_lengths)) if completed_lengths else 240

    for s_i, e_i, d_s in day_segments:
        m = e_i - s_i
        day_cum_amt = np.cumsum(bar_amt[s_i:e_i])
        day_cum_vol = np.cumsum(bar_vol[s_i:e_i])
        seg_fb = np.where(np.isfinite(vwap_fallback[s_i:e_i]) & (vwap_fallback[s_i:e_i] > 0.0), vwap_fallback[s_i:e_i], closes[s_i:e_i])

        # 计算当日最老一天平滑淡出系数 fade: 首根 bar=1.0(无缝衔接昨日收盘), 末根 bar=0.0(精确等于N日收盘VWAP)
        if m <= 1:
            fade = np.zeros(m, dtype=float)
        elif s_i < latest_day_start_idx:
            fade = np.clip(1.0 - np.arange(m, dtype=float) / float(m - 1), 0.0, 1.0)
        else:
            denom = float(max(m, typical_bars) - 1)
            fade = np.clip(1.0 - np.arange(m, dtype=float) / max(1.0, denom), 0.0, 1.0)

        prev_days = [dd for dd in all_days if dd < d_s]
        for key, win_days in TDX_ALIGN_VWAP_WINDOWS:
            k_prev = win_days - 1
            sub_days = prev_days[-k_prev:] if k_prev > 0 and len(prev_days) >= k_prev else prev_days
            hpv = sum(day_pv_map[dd][0] for dd in sub_days)
            hv = sum(day_pv_map[dd][1] for dd in sub_days)
            if len(prev_days) >= win_days:
                old_amt, old_vol = day_pv_map[prev_days[-win_days]]
                num = hpv + old_amt * fade + day_cum_amt
                den = hv + old_vol * fade + day_cum_vol
            else:
                num = hpv + day_cum_amt
                den = hv + day_cum_vol
            vals = np.where(den > 0.0, num / np.where(den > 0.0, den, 1.0), seg_fb)
            curves[key][s_i:e_i] = vals

    # 最新交易日最高价 H
    seg_high = highs[latest_day_start_idx:n]
    seg_close = closes[latest_day_start_idx:n]
    valid_h = seg_high[np.isfinite(seg_high) & (seg_high > 0.0)]
    if valid_h.size > 0:
        today_high = float(np.max(valid_h))
    else:
        valid_c = seg_close[np.isfinite(seg_close) & (seg_close > 0.0)]
        today_high = float(np.max(valid_c)) if valid_c.size > 0 else 0.0

    latest_values: Dict[str, float] = {"H": today_high}
    slopes: Dict[str, str] = {}
    slope_per_bar: Dict[str, float] = {}
    for key, _ in TDX_ALIGN_VWAP_WINDOWS:
        arr = curves[key]
        valid = arr[np.isfinite(arr) & (arr > 0.0)]
        latest_values[key] = float(valid[-1]) if valid.size > 0 else 0.0
        arrow, slp = compute_curve_slope(arr, lookback=120)
        slopes[key] = arrow
        slope_per_bar[key] = slp

    return TdxAlignOverlayData(
        curves=curves,
        latest_values=latest_values,
        slopes=slopes,
        slope_per_bar=slope_per_bar,
        latest_day_start_idx=latest_day_start_idx,
        today_high=today_high,
        is_kline=False,
    )


def compute_tdx_align_kline(
    df: pd.DataFrame,
    period_mode: str = "day",
    daily_pv_history: Sequence[Tuple[str, float, float]] = (),
    is_index: bool = False,
) -> Optional[TdxAlignOverlayData]:
    """计算 K 线模式下的 H / 3V / 5V / 10V / 20V 曲线与趋势斜率。"""
    p_mode = str(period_mode or "day").lower().strip()
    if p_mode in ("5m", "15m", "30m", "60m"):
        overlay = compute_tdx_align_intraday(df, daily_pv_history=daily_pv_history, is_index=is_index)
        if overlay is not None:
            overlay.is_kline = True
        return overlay
    if p_mode != "day":
        return None
    if df is None or df.empty or "close" not in df.columns:
        return None

    n = len(df)
    closes = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    highs = (
        pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        if "high" in df.columns
        else closes.copy()
    )
    vol_col = "vol" if "vol" in df.columns else ("volume" if "volume" in df.columns else None)
    if vol_col is None:
        return None
    vols_raw = pd.to_numeric(df[vol_col], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    has_amt = "amount" in df.columns
    amts_raw = (
        pd.to_numeric(df["amount"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        if has_amt
        else np.zeros(n, dtype=float)
    )
    bar_amt, bar_vol = _calibrate_amount_to_yuan_and_shares(closes, vols_raw, amts_raw, has_amt, is_index)

    s_amt = pd.Series(bar_amt)
    s_vol = pd.Series(bar_vol)
    curves: Dict[str, np.ndarray] = {}
    latest_values: Dict[str, float] = {}
    slopes: Dict[str, str] = {}
    slope_per_bar: Dict[str, float] = {}

    for key, win_days in TDX_ALIGN_VWAP_WINDOWS:
        num = s_amt.rolling(win_days, min_periods=1).sum().to_numpy(dtype=float)
        den = s_vol.rolling(win_days, min_periods=1).sum().to_numpy(dtype=float)
        arr = np.where(den > 0.0, num / np.where(den > 0.0, den, 1.0), closes)
        curves[key] = arr
        valid = arr[np.isfinite(arr) & (arr > 0.0)]
        latest_values[key] = float(valid[-1]) if valid.size > 0 else 0.0
        arrow, slp = compute_curve_slope(arr, lookback=20)
        slopes[key] = arrow
        slope_per_bar[key] = slp

    last_h = float(highs[-1]) if np.isfinite(highs[-1]) and highs[-1] > 0.0 else float(closes[-1])
    latest_values["H"] = last_h

    return TdxAlignOverlayData(
        curves=curves,
        latest_values=latest_values,
        slopes=slopes,
        slope_per_bar=slope_per_bar,
        latest_day_start_idx=max(0, n - 1),
        today_high=last_h,
        is_kline=True,
    )
