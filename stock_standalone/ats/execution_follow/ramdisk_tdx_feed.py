# -*- coding: utf-8 -*-
"""
ats/execution_follow/ramdisk_tdx_feed.py
----------------------------------------
四维极限性能只读数据管线（零主线程 IO）：
- L0 日线定位层：统一使用 tdd.get_tdx_Exp_day_to_df(code, dl=60, fastohlc=True/False) 两段式加载（严禁使用 _lday）；
- L1 多日分时缓存层：优先 RAMDisk minute_kline_cache.pkl (Zstd stream_reader 按 mtime 懒加载)，
  缺失/补齐时安全只读查询 sina_MultiIndex_data.h5 (/all_30 索引条件查询)；
- L2/L3 当日实时直连层：复用 TDXConnectionPoolFactory 单例补齐当日 1 分钟线，并以 1~3s 批量 Quotes 直连迭代。
"""

from __future__ import annotations

import datetime
import logging
import os
import pickle
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ats.execution_follow.contracts import (
    DAILY_ZONE_BEAR_PRESSURE,
    DAILY_ZONE_HIGH_EXHAUSTION,
    DAILY_ZONE_LOW_REVERSAL,
    DAILY_ZONE_MID_TREND,
    DAILY_ZONE_UNKNOWN,
    DailyContext,
    IntradayBar,
    norm_code6,
    safe_float,
)

logger = logging.getLogger("ats.execution_follow.feed")


_RE_FULL_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_RE_MD_DATE = re.compile(r"(?<!\d)(\d{2}-\d{2})(?!\d)")
_RE_HHMM = re.compile(r"(?<!\d)(\d{2}:\d{2})(?!\d)")


def _extract_bar_date_hhmm(idx: Any, row: Any, fallback_date: str) -> Tuple[str, str]:
    """兼容列字段与 DatetimeIndex / 字符串索引 ('09:31' / '12-25 09:31' / Timestamp) 解析日期和 HH:MM。"""
    ds = ""
    hm = ""
    year_prefix = str(fallback_date or datetime.datetime.now().strftime("%Y-%m-%d"))[:4]

    # 1. 日期优先取 row['date'] -> row['datetime'] -> idx -> fallback_date
    raw_date = str(row.get("date", "") or "").strip()
    if len(raw_date) >= 10:
        m = _RE_FULL_DATE.search(raw_date)
        if m:
            ds = m.group(1)

    raw_dt = str(row.get("datetime", "") or "").strip()
    if raw_dt:
        if not ds:
            m = _RE_FULL_DATE.search(raw_dt)
            if m:
                ds = m.group(1)
        m_hm = _RE_HHMM.search(raw_dt)
        if m_hm:
            hm = m_hm.group(1)

    # 2. 时间优先取 row['time_only'] -> row['time'] -> idx
    for col in ("time_only", "time"):
        if hm:
            break
        raw_t = str(row.get(col, "") or "").strip()
        if raw_t:
            m_hm = _RE_HHMM.search(raw_t)
            if m_hm:
                hm = m_hm.group(1)

    # 3. 索引兜底（TDX fetch_intraday_bars 的 09:31..15:00 就在 df.index 中！）
    if idx is not None and (not ds or not hm):
        if isinstance(idx, (datetime.datetime, pd.Timestamp)):
            if not ds:
                ds = idx.strftime("%Y-%m-%d")
            if not hm:
                hm = idx.strftime("%H:%M")
        else:
            s_idx = str(idx).strip()
            if not ds:
                m_fd = _RE_FULL_DATE.search(s_idx)
                if m_fd:
                    ds = m_fd.group(1)
                else:
                    m_md = _RE_MD_DATE.search(s_idx)
                    if m_md:
                        ds = f"{year_prefix}-{m_md.group(1)}"
            if not hm:
                m_hm = _RE_HHMM.search(s_idx)
                if m_hm:
                    hm = m_hm.group(1)

    if not ds:
        ds = str(fallback_date or datetime.datetime.now().strftime("%Y-%m-%d"))[:10]
    return ds, hm


def _resolve_active_trade_date(now_dt: Optional[datetime.datetime] = None) -> str:
    """解析当前有效交易日（周末/节假日/盘前 <09:15 自动回退最近已完成交易日，杜绝周六假日期）。"""
    dt = now_dt or datetime.datetime.now()
    today_s = dt.strftime("%Y-%m-%d")
    hhmm = dt.hour * 100 + dt.minute
    try:
        from JohnsonUtil import commonTips as cct
        if bool(cct.get_day_istrade_date(today_s)) and hhmm >= 915:
            return today_s
        last_td = str(cct.last_tddate(1) or "").strip()[:10]
        if len(last_td) == 10:
            return last_td
    except Exception:
        pass
    d = dt.date()
    if hhmm < 915:
        d -= datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _safe_resolve_ramdisk(filename: str) -> Optional[Path]:
    """统一通过 cct.get_ramdisk_path + sys_utils.safe_resolve_path 解析 RAMDisk 文件路径。"""
    raw = ""
    try:
        from JohnsonUtil import commonTips as cct
        raw = str(cct.get_ramdisk_path(filename) or "")
    except Exception:
        raw = ""
    if not raw:
        return None
    try:
        from sys_utils import safe_resolve_path
        return Path(safe_resolve_path(raw))
    except Exception:
        return Path(raw)


def _normalize_tdd_daily_df(df: pd.DataFrame) -> pd.DataFrame:
    """确保日线按交易日升序排列且带统一 date 字符串列。"""
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if "date" in out.columns:
        out["_date_str"] = out["date"].astype(str).str.slice(0, 10)
    else:
        out["_date_str"] = pd.Index(out.index).astype(str).str.slice(0, 10)
    out = out[out["_date_str"].str.len() == 10].sort_values("_date_str").drop_duplicates("_date_str", keep="last")
    return out


def _compute_consecutive_up_days(closes: np.ndarray) -> int:
    if len(closes) < 2:
        return 0
    cnt = 0
    for i in range(len(closes) - 1, 0, -1):
        if closes[i] > closes[i - 1]:
            cnt += 1
        else:
            break
    return cnt


def _classify_daily_zone(
    *,
    last_close: float,
    ma5: float,
    ma10: float,
    ma20: float,
    ch_slope_deg: float,
    ch_upper: float,
    ch_lower: float,
    td_sell: int,
    td_buy: int,
    consec_up: int,
    resist_today: float,
    support_today: float,
) -> str:
    if last_close <= 0.0:
        return DAILY_ZONE_UNKNOWN
    if (
        td_sell >= 7
        or consec_up >= 5
        or (resist_today > 0.0 and last_close >= resist_today * 0.992)
        or (ch_upper > 0.0 and last_close >= ch_upper * 0.992)
    ):
        return DAILY_ZONE_HIGH_EXHAUSTION
    if ch_slope_deg < -3.0 and (
        (ma20 > 0.0 and last_close < ma20 * 0.995)
        or (ma10 > 0.0 and last_close < ma10 * 0.995)
    ):
        return DAILY_ZONE_BEAR_PRESSURE
    if (
        td_buy >= 7
        or (ch_lower > 0.0 and last_close <= ch_lower * 1.03)
        or (support_today > 0.0 and last_close <= support_today * 1.025)
    ):
        return DAILY_ZONE_LOW_REVERSAL
    if ma5 > 0.0 and ma20 > 0.0 and last_close >= ma5 and ma5 >= ma20 * 0.99:
        return DAILY_ZONE_MID_TREND
    return DAILY_ZONE_MID_TREND


def build_daily_context_from_df(
    code: str,
    df_raw: pd.DataFrame,
    *,
    asof_date: Optional[str] = None,
    is_full: bool = False,
) -> DailyContext:
    """
    从 tdd.get_tdx_Exp_day_to_df 的输出构建 DailyContext。
    严格剔除 asof_date 当日（如果传入），保证 hist_pv_by_k / hist_vol_by_k 只含前 k-1 个已完成交易日！
    """
    c6 = norm_code6(code)
    df = _normalize_tdd_daily_df(df_raw)
    if df.empty:
        return DailyContext(code=c6, asof_date=asof_date or "", is_valid=False, error="empty_daily_df")

    today_s = asof_date or datetime.datetime.now().strftime("%Y-%m-%d")
    hist = df[df["_date_str"] < today_s]
    if hist.empty:
        # 复盘/非交易日兜底取全部历史（但不冒充未来）
        hist = df[df["_date_str"] <= today_s]
    if hist.empty:
        return DailyContext(code=c6, asof_date=today_s, is_valid=False, error="no_hist_before_asof")

    # 校验并计算精确 amount/vol 单位量纲（每股均价应在 [low*0.9, high*1.1] 内）
    opens = pd.to_numeric(hist["open"], errors="coerce").to_numpy(dtype=float)
    highs = pd.to_numeric(hist["high"], errors="coerce").to_numpy(dtype=float)
    lows = pd.to_numeric(hist["low"], errors="coerce").to_numpy(dtype=float)
    closes = pd.to_numeric(hist["close"], errors="coerce").to_numpy(dtype=float)
    vols = pd.to_numeric(hist["vol"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    if "amount" in hist.columns:
        amts = pd.to_numeric(hist["amount"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    else:
        amts = closes * vols

    # 自动检测 amount / vol 是否存在 100 倍单位差异
    valid_mask = (vols > 0.0) & (amts > 0.0) & (closes > 0.0)
    if np.any(valid_mask):
        sample_vw = amts[valid_mask][-1] / vols[valid_mask][-1]
        sample_c = closes[valid_mask][-1]
        if sample_vw > sample_c * 20.0:
            amts = amts / 100.0
        elif sample_vw < sample_c * 0.05:
            amts = amts * 100.0

    # 前 k-1 日静态累计 (k_prev in {2,4,9,19} -> 对应当日实时 3V/5V/10V/20V)
    hist_pv_by_k: Dict[int, float] = {}
    hist_vol_by_k: Dict[int, float] = {}
    for k_prev in (2, 4, 9, 19):
        sub_a = amts[-k_prev:] if len(amts) >= k_prev else amts
        sub_v = vols[-k_prev:] if len(vols) >= k_prev else vols
        hist_pv_by_k[k_prev] = float(np.nansum(sub_a))
        hist_vol_by_k[k_prev] = float(np.nansum(sub_v))

    prev_c = float(closes[-1]) if np.isfinite(closes[-1]) else 0.0
    prev_h = float(highs[-1]) if np.isfinite(highs[-1]) else prev_c
    prev_l = float(lows[-1]) if np.isfinite(lows[-1]) else prev_c
    prev_v = float(vols[-1]) if vols[-1] > 0 else 0.0
    prev_vw = (float(amts[-1]) / prev_v) if (prev_v > 0 and amts[-1] > 0) else prev_c
    if not (prev_l * 0.9 <= prev_vw <= prev_h * 1.1):
        prev_vw = prev_c

    avg_vol_5d = float(np.nanmean(vols[-5:])) if len(vols) >= 1 else 0.0
    consec_up = _compute_consecutive_up_days(closes)

    def _last(col: str, default: float = 0.0) -> float:
        if col not in hist.columns:
            return default
        return safe_float(hist[col].iloc[-1], default)

    ma5 = _last("ma5d", float(np.nanmean(closes[-5:])) if len(closes) >= 1 else 0.0)
    ma10 = _last("ma10d", float(np.nanmean(closes[-10:])) if len(closes) >= 1 else 0.0)
    ma20 = _last("ma20d", float(np.nanmean(closes[-20:])) if len(closes) >= 1 else 0.0)
    td_buy = int(round(_last("td_buy", 0.0)))
    td_sell = int(round(_last("td_sell", 0.0)))
    ch_upper = _last("ch_upper", 0.0)
    ch_mid = _last("ch_mid", 0.0)
    ch_lower = _last("ch_lower", 0.0)
    ch_slope_deg = _last("ch_slope_deg", 0.0)
    support_today = _last("support_today", _last("support", 0.0))
    resist_today = _last("resist_today", _last("resist", 0.0))
    reversal_line = _last("reversal_line", _last("cdp_reversal", 0.0))
    daily_obv = _last("obv_val", 0.0)
    daily_maobv = _last("maobv", 0.0)

    # CAPITAL 字段在不同版本 tdd 中可能非真实流通股本，优先使用 ratio1~ratio5 精确换手率反推
    ratio_vals = [_last(f"ratio{i}", 0.0) for i in range(1, 6)]
    valid_ratios = [r for r in ratio_vals if r > 0.0]
    last_ratio1 = ratio_vals[0] if ratio_vals else 0.0

    capital_shares = 0.0
    if last_ratio1 > 0.0 and prev_v > 0.0:
        capital_shares = prev_v / (last_ratio1 / 100.0)
    else:
        raw_cap = _last("CAPITAL", 0.0)
        capital_shares = raw_cap
        if 0.0 < raw_cap < 1_000_000.0 and avg_vol_5d > 1_000_000.0:
            capital_shares = raw_cap * 10000.0
        elif 0.0 < raw_cap < 10_000_000.0 and avg_vol_5d > 50_000_000.0:
            capital_shares = raw_cap * 100.0

    if valid_ratios:
        avg_turnover_5d = float(sum(valid_ratios) / len(valid_ratios))
    else:
        avg_turnover_5d = (avg_vol_5d / capital_shares * 100.0) if capital_shares > 0 else 0.0

    # 保存最近 25 日 (date, amount, vol) 供微缩图绘制滚动 3V/5V/20V 曲线
    date_strs = hist["_date_str"].tolist()
    recent_days_pv_vol: List[Tuple[str, float, float]] = [
        (str(d), float(a), float(v))
        for d, a, v in zip(date_strs[-25:], amts[-25:], vols[-25:])
    ]

    # 严格因果的逐日日线定位快照（仅使用 <= i-1 的已完成日线，杜绝未来函数）
    pos_map: Dict[str, Dict[str, Any]] = {}
    try:
        df_c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
        df_h = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        df_l = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
        df_v = pd.to_numeric(df["vol"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        df_m5 = (
            pd.to_numeric(df["ma5d"], errors="coerce").to_numpy(dtype=float)
            if "ma5d" in df.columns
            else pd.Series(df_c).rolling(5, min_periods=1).mean().to_numpy(dtype=float)
        )
        df_m10 = (
            pd.to_numeric(df["ma10d"], errors="coerce").to_numpy(dtype=float)
            if "ma10d" in df.columns
            else pd.Series(df_c).rolling(10, min_periods=1).mean().to_numpy(dtype=float)
        )
        df_m20 = (
            pd.to_numeric(df["ma20d"], errors="coerce").to_numpy(dtype=float)
            if "ma20d" in df.columns
            else pd.Series(df_c).rolling(20, min_periods=1).mean().to_numpy(dtype=float)
        )
        df_tdb = (
            pd.to_numeric(df["td_buy"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            if "td_buy" in df.columns
            else np.zeros(len(df), dtype=float)
        )
        df_tds = (
            pd.to_numeric(df["td_sell"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            if "td_sell" in df.columns
            else np.zeros(len(df), dtype=float)
        )
        df_dates = df["_date_str"].tolist()
        n_df = len(df_dates)
        # 检查 df_v 与 vols 单位是否一致（以 hist 末端为准）
        start_i = max(1, n_df - 32)
        for i in range(start_i, n_df):
            ds_i = str(df_dates[i])
            if not ds_i:
                continue
            m5_p = float(df_m5[i - 1]) if np.isfinite(df_m5[i - 1]) and df_m5[i - 1] > 0 else float(df_c[i - 1])
            m10_p = float(df_m10[i - 1]) if np.isfinite(df_m10[i - 1]) and df_m10[i - 1] > 0 else m5_p
            m20_p = float(df_m20[i - 1]) if np.isfinite(df_m20[i - 1]) and df_m20[i - 1] > 0 else m10_p
            m20_6 = float(df_m20[max(0, i - 6)]) if np.isfinite(df_m20[max(0, i - 6)]) and df_m20[max(0, i - 6)] > 0 else m20_p
            c_p = float(df_c[i - 1]) if np.isfinite(df_c[i - 1]) and df_c[i - 1] > 0 else m20_p
            ma_spr = (max(m5_p, m10_p, m20_p) - min(m5_p, m10_p, m20_p)) / max(m20_p, 1e-6) * 100.0
            m20_slp = (m20_p / max(m20_6, 1e-6) - 1.0) * 100.0
            b20_p = (c_p / max(m20_p, 1e-6) - 1.0) * 100.0
            avg_v5_p = float(np.nanmean(df_v[max(0, i - 5):i])) if i > 0 else 0.0
            ph5 = float(np.nanmax(df_h[max(0, i - 5):i])) if i > 0 else c_p
            pl5 = float(np.nanmin(df_l[max(0, i - 5):i])) if i > 0 else c_p
            tdb_p = int(round(df_tdb[i - 1]))
            tds_p = int(round(df_tds[i - 1]))
            if tds_p >= 7 or b20_p >= 8.0:
                z_i = DAILY_ZONE_HIGH_EXHAUSTION
            elif m20_slp <= -2.5 and b20_p <= -3.5:
                z_i = DAILY_ZONE_BEAR_PRESSURE
            elif tdb_p >= 5 or b20_p <= -3.5:
                z_i = DAILY_ZONE_LOW_REVERSAL
            else:
                z_i = DAILY_ZONE_MID_TREND
            pos_map[ds_i] = {
                "ma5_prev": round(m5_p, 3),
                "ma10_prev": round(m10_p, 3),
                "ma20_prev": round(m20_p, 3),
                "ma_spread_pct": round(ma_spr, 2),
                "ma20_slope_5d_pct": round(m20_slp, 2),
                "bias20_prev_pct": round(b20_p, 2),
                "avg_vol_5d": round(avg_v5_p, 1),
                "prev_high_5d": round(ph5, 3),
                "prev_low_5d": round(pl5, 3),
                "prev_close": round(c_p, 3),
                "td_buy": tdb_p,
                "td_sell": tds_p,
                "zone": z_i,
                "entry_allowed": bool(tds_p < 7 and b20_p <= 7.5),
            }
    except Exception:
        pos_map = {}

    zone = _classify_daily_zone(
        last_close=prev_c, ma5=ma5, ma10=ma10, ma20=ma20,
        ch_slope_deg=ch_slope_deg, ch_upper=ch_upper, ch_lower=ch_lower,
        td_sell=td_sell, td_buy=td_buy, consec_up=consec_up,
        resist_today=resist_today, support_today=support_today,
    )
    return DailyContext(
        code=c6,
        asof_date=str(hist["_date_str"].iloc[-1]),
        daily_zone=zone,
        td_buy=td_buy,
        td_sell=td_sell,
        consecutive_up_days=consec_up,
        ch_upper=round(ch_upper, 3),
        ch_mid=round(ch_mid, 3),
        ch_lower=round(ch_lower, 3),
        ch_slope_deg=round(ch_slope_deg, 2),
        support_today=round(support_today, 3),
        resist_today=round(resist_today, 3),
        reversal_line=round(reversal_line, 3),
        ma5d=round(ma5, 3),
        ma10d=round(ma10, 3),
        ma20d=round(ma20, 3),
        capital_shares=capital_shares,
        avg_vol_5d=avg_vol_5d,
        avg_turnover_5d=round(avg_turnover_5d, 3),
        daily_obv=daily_obv,
        daily_maobv=daily_maobv,
        hist_pv_by_k=hist_pv_by_k,
        hist_vol_by_k=hist_vol_by_k,
        recent_days_pv_vol=recent_days_pv_vol,
        daily_positioning_by_date=pos_map,
        prev_close=round(prev_c, 3),
        prev_high=round(prev_h, 3),
        prev_low=round(prev_l, 3),
        prev_vwap=round(prev_vw, 3),
        is_full_enriched=bool(is_full),
        is_valid=True,
    )


class RamdiskTdxDataFeed:
    """
    线程安全的三级只读数据接入器（严禁在 Qt UI 主线程调用磁盘/网络 IO 方法）。
    """

    def __init__(
        self,
        *,
        minute_cache_path: Optional[str | Path] = None,
        sina_h5_path: Optional[str | Path] = None,
        daily_loader: Optional[Callable[[str, int, bool], pd.DataFrame]] = None,
        quote_fetcher: Optional[Callable[[List[str]], List[Dict[str, Any]]]] = None,
        intraday_fetcher: Optional[Callable[[str], pd.DataFrame]] = None,
        multiday_fetcher: Optional[Callable[[str, int], pd.DataFrame]] = None,
    ):
        self._lock = threading.RLock()
        self._minute_cache_path = Path(minute_cache_path) if minute_cache_path else None
        self._sina_h5_path = Path(sina_h5_path) if sina_h5_path else None
        self._daily_loader = daily_loader
        self._quote_fetcher = quote_fetcher
        self._intraday_fetcher = intraday_fetcher
        self._multiday_fetcher = multiday_fetcher

        # 缓存
        self._daily_cache: Dict[Tuple[str, str, bool], DailyContext] = {}
        self._daily_kline_cache: Dict[Tuple[str, str, int], pd.DataFrame] = {}
        self._tdx_multiday_cache: Dict[Tuple[str, int, str], List[IntradayBar]] = {}
        self._pkl_sig: Optional[Tuple[str, float, int]] = None
        self._pkl_data: Dict[str, Any] = {}
        self._h5_bars_cache: Dict[Tuple[str, str], List[IntradayBar]] = {}
        self._cache_prune_day: str = ""
        self._last_tdx_error: str = ""
        self._enrich_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="FollowTddEnrich")

    def _prune_stale_day_caches_locked(self, cur_day: str) -> None:
        """跨日自动驱逐历史日期缓存键，防止 24×7 长期运行内存缓慢增长。"""
        d_s = str(cur_day or "")[:10]
        if not d_s or d_s <= self._cache_prune_day:
            return
        self._cache_prune_day = d_s
        for k in [k for k in self._daily_cache if str(k[1]) < d_s]:
            self._daily_cache.pop(k, None)
        for k in [k for k in self._daily_kline_cache if str(k[1]) < d_s]:
            self._daily_kline_cache.pop(k, None)
        for k in [k for k in self._tdx_multiday_cache if str(k[2]) < d_s]:
            self._tdx_multiday_cache.pop(k, None)
        if len(self._h5_bars_cache) > 64:
            self._h5_bars_cache.clear()

    def close(self) -> None:
        try:
            self._enrich_pool.shutdown(wait=False)
        except Exception:
            pass

    def _get_minute_pkl_path(self) -> Optional[Path]:
        if self._minute_cache_path is not None:
            return self._minute_cache_path
        return _safe_resolve_ramdisk("minute_kline_cache.pkl")

    def _get_sina_h5_path(self) -> Optional[Path]:
        if self._sina_h5_path is not None:
            return self._sina_h5_path
        return _safe_resolve_ramdisk("sina_MultiIndex_data.h5")

    # ── L0: 两段式 tdd 日线上下文加载 ──────────────────────────────────────────
    def load_daily_context(
        self, code: str, *, full: bool = False, asof_date: Optional[str] = None
    ) -> DailyContext:
        c6 = norm_code6(code)
        day_key = asof_date or datetime.datetime.now().strftime("%Y-%m-%d")
        cache_key = (c6, day_key, bool(full))
        with self._lock:
            self._prune_stale_day_caches_locked(day_key)
            if not full:
                # 优先返回后台 Stage 2 已补齐的 full=True 384 列上下文，防止被 fastohlc 覆盖回退
                hit_full = self._daily_cache.get((c6, day_key, True))
                if hit_full is not None:
                    return hit_full
            hit = self._daily_cache.get(cache_key)
            if hit is not None:
                return hit

        try:
            if self._daily_loader is not None:
                df = self._daily_loader(c6, 60, bool(full))
            else:
                from JSONData import tdx_data_Day as tdd
                df = tdd.get_tdx_Exp_day_to_df(c6, dl=60, fastohlc=(not full))
            ctx = build_daily_context_from_df(c6, df, asof_date=day_key, is_full=full)
        except Exception as exc:
            logger.debug("[RamdiskTdxDataFeed] tdd 加载失败 %s (full=%s): %s", c6, full, exc)
            ctx = DailyContext(code=c6, asof_date=day_key, is_valid=False, error=str(exc))

        with self._lock:
            if ctx.is_valid:
                self._daily_cache[cache_key] = ctx
        return ctx

    def schedule_full_daily_enrich(
        self, code: str, *, asof_date: Optional[str] = None,
        on_done: Optional[Callable[[DailyContext], None]] = None,
    ) -> None:
        """Stage 2: 后台线程池静默补齐 tdd 384 列全预处理指标。"""
        c6 = norm_code6(code)
        day_key = asof_date or datetime.datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            if (c6, day_key, True) in self._daily_cache:
                return

        def _work() -> None:
            ctx = self.load_daily_context(c6, full=True, asof_date=day_key)
            if ctx.is_valid and on_done is not None:
                try:
                    on_done(ctx)
                except Exception:
                    pass

        try:
            self._enrich_pool.submit(_work)
        except Exception:
            pass

    # ── L1a: RAMDisk minute_kline_cache.pkl (Zstd 流式解压) ───────────────────
    def _ensure_pkl_loaded(self) -> Dict[str, Any]:
        p = self._get_minute_pkl_path()
        if p is None or not p.is_file():
            return {}
        try:
            st = p.stat()
            sig = (str(p), float(st.st_mtime), int(st.st_size))
        except OSError:
            return {}

        with self._lock:
            if self._pkl_sig == sig and self._pkl_data:
                return self._pkl_data

        data: Dict[str, Any] = {}
        try:
            from ats.fusion.shadow_compression import load_pickle_auto
            payload = load_pickle_auto(p)
            if isinstance(payload, dict):
                data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        except Exception as exc:
            logger.warning("[RamdiskTdxDataFeed] 读取 minute_kline_cache.pkl 失败 (%s): %s", p, exc)
            return {}

        with self._lock:
            self._pkl_sig = sig
            self._pkl_data = data
        return data

    def load_multiday_bars_from_pkl(self, code: str, *, max_days: int = 5) -> List[IntradayBar]:
        """从 RAMDisk minute_kline_cache.pkl 提取指定标的近 N 日分时柱。"""
        c6 = norm_code6(code)
        store = self._ensure_pkl_loaded()
        arr = store.get(c6)
        if arr is None or len(arr) == 0:
            return []

        bars: List[IntradayBar] = []
        try:
            names = getattr(getattr(arr, "dtype", None), "names", None) or ()
            if not names:
                return []
            has_amt = "amount" in names
            for row in arr:
                t_raw = int(row["time"])
                if t_raw <= 0:
                    continue
                t_sec = t_raw / 1000.0 if t_raw > 5e11 else float(t_raw)
                dt = datetime.datetime.fromtimestamp(t_sec)
                ds = dt.strftime("%Y-%m-%d")
                hm = dt.strftime("%H:%M")
                o = safe_float(row["open"])
                h = safe_float(row["high"])
                l = safe_float(row["low"])
                c = safe_float(row["close"])
                v = safe_float(row["volume"])
                if c <= 0.0:
                    continue
                amt = safe_float(row["amount"]) if has_amt else (c * v)
                bars.append(IntradayBar(
                    ts=t_sec, date=ds, hhmm=hm,
                    open=o or c, high=h or c, low=l or c, close=c,
                    volume=v, amount=amt,
                ))
        except Exception as exc:
            logger.debug("[RamdiskTdxDataFeed] 解析 pkl %s 失败: %s", c6, exc)
            return []

        if not bars:
            return []
        bars.sort(key=lambda b: b.ts)
        keep_days = sorted({b.date for b in bars})[-max(1, int(max_days)):]
        keep_set = set(keep_days)
        return [b for b in bars if b.date in keep_set]

    # ── L1b: RAMDisk sina_MultiIndex_data.h5 只读索引查询备源 ─────────────────
    def load_multiday_bars_from_sina_h5(self, code: str, *, max_days: int = 5) -> List[IntradayBar]:
        """当 minute_kline_cache.pkl 缺失时，按 /all_30 索引只读查询 sina_MultiIndex_data.h5。"""
        c6 = norm_code6(code)
        p = self._get_sina_h5_path()
        if p is None or not p.is_file():
            return []
        try:
            sig = f"{p.stat().st_mtime:.1f}_{p.stat().st_size}"
        except OSError:
            return []

        with self._lock:
            hit = self._h5_bars_cache.get((c6, sig))
            if hit is not None:
                return list(hit)

        df = None
        SafeHDFStore = None
        h5_lock = None
        try:
            from JSONData.tdx_hdf5_api import SafeHDFStore as _SafeHDFStore, _HDF_GLOBAL_LOCK as _h5_lock
            SafeHDFStore = _SafeHDFStore
            h5_lock = _h5_lock
        except Exception:
            pass
        for attempt in range(2):
            try:
                if SafeHDFStore is not None:
                    with SafeHDFStore(str(p), mode="r", lock_timeout=5.0) as store:
                        if "/all_30" in store.keys():
                            df = store.select("/all_30", where=f'code=="{c6}"')
                elif h5_lock is not None:
                    with h5_lock:
                        with pd.HDFStore(str(p), mode="r") as store:
                            if "/all_30" in store.keys():
                                df = store.select("/all_30", where=f'code=="{c6}"')
                else:
                    with pd.HDFStore(str(p), mode="r") as store:
                        if "/all_30" in store.keys():
                            df = store.select("/all_30", where=f'code=="{c6}"')
                break
            except Exception as exc:
                if attempt == 1:
                    logger.debug("[RamdiskTdxDataFeed] 查询 sina_MultiIndex_data.h5 %s 失败: %s", c6, exc)
                    return []
                time.sleep(0.05)

        if df is None or df.empty:
            return []

        bars: List[IntradayBar] = []
        try:
            idx_vals = df.index.get_level_values(-1)
            closes = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
            highs = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float) if "high" in df.columns else closes
            lows = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float) if "low" in df.columns else closes
            vols = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0).to_numpy(dtype=float) if "volume" in df.columns else np.zeros(len(closes))
            prev_cum_v = 0.0
            prev_day = ""
            for ts_obj, c, h, l, v_cum in zip(idx_vals, closes, highs, lows, vols):
                if pd.isna(ts_obj) or not np.isfinite(c) or c <= 0.0:
                    continue
                ts_dt = pd.Timestamp(ts_obj).to_pydatetime()
                ds = ts_dt.strftime("%Y-%m-%d")
                hm = ts_dt.strftime("%H:%M")
                if ds != prev_day:
                    prev_cum_v = 0.0
                    prev_day = ds
                dv = max(0.0, v_cum - prev_cum_v) if v_cum >= prev_cum_v else max(0.0, v_cum)
                prev_cum_v = max(prev_cum_v, v_cum)
                bars.append(IntradayBar(
                    ts=ts_dt.timestamp(), date=ds, hhmm=hm,
                    open=c, high=h if np.isfinite(h) and h > 0 else c,
                    low=l if np.isfinite(l) and l > 0 else c,
                    close=c, volume=dv, amount=c * dv,
                ))
        except Exception as exc:
            logger.debug("[RamdiskTdxDataFeed] 解析 sina_h5 %s 失败: %s", c6, exc)
            return []

        if not bars:
            return []
        bars.sort(key=lambda b: b.ts)
        keep_days = sorted({b.date for b in bars})[-max(1, int(max_days)):]
        keep_set = set(keep_days)
        res = [b for b in bars if b.date in keep_set]
        with self._lock:
            self._h5_bars_cache[(c6, sig)] = res
        return list(res)

    def load_multiday_bars(self, code: str, *, max_days: int = 5) -> List[IntradayBar]:
        """优先从 minute_kline_cache.pkl 读取，缺失时安全回退 sina_MultiIndex_data.h5。"""
        bars = self.load_multiday_bars_from_pkl(code, max_days=max_days)
        if bars:
            return bars
        return self.load_multiday_bars_from_sina_h5(code, max_days=max_days)

    # ── L2: TDX 当日 1m 分时补齐 ──────────────────────────────────────────────
    def fetch_today_minute_bars(self, code: str) -> List[IntradayBar]:
        c6 = norm_code6(code)
        df = None
        try:
            if self._intraday_fetcher is not None:
                df = self._intraday_fetcher(c6)
            else:
                from ats.tdx_realtime_fetcher import TDXConnectionPoolFactory
                fetcher = TDXConnectionPoolFactory.get_fetcher()
                if fetcher is not None:
                    df = fetcher.fetch_intraday_bars(c6)
        except Exception as exc:
            self._last_tdx_error = str(exc)
            return []

        if df is None or getattr(df, "empty", True):
            return []

        attrs_td = str(getattr(df, "attrs", {}).get("trade_date", "") or "").strip()[:10]
        today_s = attrs_td if len(attrs_td) == 10 else _resolve_active_trade_date()
        bars_map: Dict[Tuple[str, str], IntradayBar] = {}
        try:
            if "date" in df.columns:
                sub = df[df["date"].astype(str).str.slice(0, 10) == today_s]
                if sub.empty:
                    sub = df
            else:
                sub = df
            for idx, row in sub.iterrows():
                ds, hm = _extract_bar_date_hhmm(idx, row, today_s)
                if not hm or not ("09:00" <= hm <= "15:15"):
                    continue
                c = safe_float(row.get("close", 0.0))
                if c <= 0.0:
                    continue
                o = safe_float(row.get("open", c)) or c
                h = safe_float(row.get("high", c)) or c
                l = safe_float(row.get("low", c)) or c
                v = safe_float(row.get("bar_vol", row.get("vol", row.get("volume", 0.0))))
                amt = safe_float(row.get("bar_amt", row.get("amount", 0.0)))
                vw = safe_float(row.get("vwap", 0.0))
                try:
                    ts = datetime.datetime.strptime(f"{ds} {hm}", "%Y-%m-%d %H:%M").timestamp()
                except Exception:
                    ts = time.time()
                bars_map[(ds, hm)] = IntradayBar(
                    ts=ts, date=ds, hhmm=hm,
                    open=o, high=h, low=l, close=c,
                    volume=max(0.0, v), amount=max(0.0, amt), vwap=vw,
                )
        except Exception as exc:
            logger.debug("[RamdiskTdxDataFeed] 解析 TDX 1m %s 失败: %s", c6, exc)
            return []
        bars = sorted(bars_map.values(), key=lambda b: (b.date, b.hhmm))
        return bars

    # ── L3: TDX 1~3s 批量实时 Quotes 直连 ────────────────────────────────────
    def fetch_batch_quotes(self, codes: List[str]) -> Dict[str, Dict[str, Any]]:
        clean = [norm_code6(c) for c in codes if norm_code6(c)]
        clean = list(dict.fromkeys(clean))
        if not clean:
            return {}
        raw_rows: List[Dict[str, Any]] = []
        try:
            if self._quote_fetcher is not None:
                raw_rows = list(self._quote_fetcher(clean) or [])
            else:
                from ats.tdx_realtime_fetcher import TDXConnectionPoolFactory
                fetcher = TDXConnectionPoolFactory.get_fetcher()
                if fetcher is not None:
                    raw_rows = list(fetcher.get_security_quotes_safe(clean, force=False) or [])
            self._last_tdx_error = ""
        except Exception as exc:
            self._last_tdx_error = str(exc)
            logger.debug("[RamdiskTdxDataFeed] 批量 TDX 报价拉取异常: %s", exc)
            return {}

        now_dt = datetime.datetime.now()
        today_s = _resolve_active_trade_date(now_dt)
        raw_hhmm_int = now_dt.hour * 100 + now_dt.minute
        if today_s != now_dt.strftime("%Y-%m-%d") or raw_hhmm_int > 1500:
            default_hhmm_int = 1500
        else:
            default_hhmm_int = raw_hhmm_int
        out: Dict[str, Dict[str, Any]] = {}
        for r in raw_rows:
            if not isinstance(r, dict):
                continue
            c6 = norm_code6(r.get("code", ""))
            if not c6:
                continue
            price = safe_float(r.get("price", r.get("close", r.get("now", 0.0))))
            op = safe_float(r.get("open", 0.0))
            hi = safe_float(r.get("high", price))
            lo = safe_float(r.get("low", price))
            prev_c = safe_float(r.get("last_close", r.get("prev_close", r.get("llastp", 0.0))))
            vol_raw = safe_float(r.get("vol", r.get("volume", 0.0)))
            amt_raw = safe_float(r.get("amount", 0.0))
            # TDX 盘口 vol 常为手，校验 amount / vol 与 price 量纲自动修正为“股”
            vol_shares = vol_raw
            if vol_raw > 0.0 and amt_raw > 0.0 and price > 0.0:
                ratio_vw = amt_raw / vol_raw
                if ratio_vw > price * 20.0:
                    vol_shares = vol_raw * 100.0
                elif ratio_vw < price * 0.05:
                    amt_raw = amt_raw * 100.0
            vw = (amt_raw / vol_shares) if (vol_shares > 0.0 and amt_raw > 0.0) else 0.0
            if vw > 0.0 and hi > 0.0 and lo > 0.0:
                if not (lo * 0.95 <= vw <= hi * 1.05):
                    vw = 0.0
            out[c6] = {
                "code": c6,
                "name": str(r.get("name", "") or "").strip(),
                "trade_date": str(r.get("trade_date", today_s) or today_s)[:10],
                "hhmm_int": int(r.get("hhmm_int", default_hhmm_int) or default_hhmm_int),
                "price": price,
                "open": op,
                "high": hi,
                "low": lo,
                "prev_close": prev_c,
                "vol_shares": vol_shares,
                "amount_yuan": amt_raw,
                "vwap": vw,
                "is_fresh": bool(price > 0.0),
            }
        return out

    # ── L2b: TDX 10日 / 20日 多日分时拉取与智能抽稀 ──────────────────────────
    def fetch_multiday_intraday_from_tdx(self, code: str, *, days: int = 10) -> List[IntradayBar]:
        """后台拉取 10日/20日 分时数据（带当日内存缓存），超过 1200 根时对历史日按 5m 窗口保高低聚合。"""
        c6 = norm_code6(code)
        req_days = max(1, int(days))
        today_s = datetime.datetime.now().strftime("%Y-%m-%d")
        cache_key = (c6, req_days, today_s)
        with self._lock:
            hit = self._tdx_multiday_cache.get(cache_key)
            if hit is not None:
                return list(hit)

        df = None
        try:
            if self._multiday_fetcher is not None:
                df = self._multiday_fetcher(c6, req_days)
            else:
                from ats.tdx_realtime_fetcher import TDXConnectionPoolFactory
                fetcher = TDXConnectionPoolFactory.get_fetcher()
                if fetcher is not None:
                    df = fetcher.fetch_multi_day_intraday_bars(c6, days=req_days)
        except Exception as exc:
            self._last_tdx_error = str(exc)
            logger.debug("[RamdiskTdxDataFeed] TDX %d日分时 %s 拉取失败: %s", req_days, c6, exc)
            return []

        if df is None or getattr(df, "empty", True):
            return []

        bars_map: Dict[Tuple[str, str], IntradayBar] = {}
        try:
            for idx, row in df.iterrows():
                ds, hm = _extract_bar_date_hhmm(idx, row, today_s)
                if not hm or not ("09:00" <= hm <= "15:15"):
                    continue
                c = safe_float(row.get("close", 0.0))
                if c <= 0.0:
                    continue
                o = safe_float(row.get("open", c)) or c
                h = safe_float(row.get("high", c)) or c
                l = safe_float(row.get("low", c)) or c
                v = max(0.0, safe_float(row.get("bar_vol", row.get("vol", row.get("volume", 0.0)))))
                amt = max(0.0, safe_float(row.get("bar_amt", row.get("amount", 0.0))))
                vw = safe_float(row.get("vwap", 0.0))
                try:
                    ts = datetime.datetime.strptime(f"{ds} {hm}", "%Y-%m-%d %H:%M").timestamp()
                except Exception:
                    ts = time.time()
                bars_map[(ds, hm)] = IntradayBar(
                    ts=ts, date=ds, hhmm=hm,
                    open=o, high=h, low=l, close=c,
                    volume=v, amount=amt, vwap=vw,
                )
        except Exception as exc:
            logger.debug("[RamdiskTdxDataFeed] 解析 TDX %d日分时 %s 失败: %s", req_days, c6, exc)
            return []

        bars = sorted(bars_map.values(), key=lambda b: (b.date, b.hhmm))

        # 关键保护：TDX fetch_multi_day_intraday_bars(days=20) 可能截止昨日，自动补齐今日 1m 分时！
        today_bars = self.fetch_today_minute_bars(c6)
        if not today_bars:
            today_bars = self.load_multiday_bars(c6, max_days=1)
        if today_bars:
            td_date = today_bars[-1].date
            existing_td_cnt = sum(1 for b in bars if b.date == td_date)
            if existing_td_cnt < len(today_bars):
                bars = [b for b in bars if b.date != td_date] + [b for b in today_bars if b.date == td_date]
                bars.sort(key=lambda b: (b.date, b.hhmm))

        if not bars:
            return []

        keep_days = sorted({b.date for b in bars})[-req_days:]
        keep_set = set(keep_days)
        bars = [b for b in bars if b.date in keep_set]

        # 超过 1200 根时保留最新交易日明细，历史日按 5 根一组保高/低/收/量/额聚合提速绘制
        if len(bars) > 1200:
            last_day = bars[-1].date
            hist = [b for b in bars if b.date != last_day]
            today_part = [b for b in bars if b.date == last_day]
            compact: List[IntradayBar] = []
            step = 5
            i = 0
            while i < len(hist):
                d_cur = hist[i].date
                chunk: List[IntradayBar] = []
                while i < len(hist) and hist[i].date == d_cur and len(chunk) < step:
                    chunk.append(hist[i])
                    i += 1
                compact.append(IntradayBar(
                    ts=chunk[-1].ts,
                    date=d_cur,
                    hhmm=chunk[-1].hhmm,
                    open=chunk[0].open,
                    high=max(x.high for x in chunk),
                    low=min(x.low for x in chunk),
                    close=chunk[-1].close,
                    volume=sum(x.volume for x in chunk),
                    amount=sum(x.amount for x in chunk),
                    vwap=chunk[-1].vwap,
                ))
            bars = compact + today_part

        with self._lock:
            self._tdx_multiday_cache[cache_key] = bars
        return list(bars)

    # ── L0b: 日线 K 线绘图数据（含 MA/5V/20V/通道/九转/OBV30）───────────────────
    def load_daily_kline_payload(
        self,
        code: str,
        *,
        dl: int = 120,
        pos: Any = None,
        live_quote: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """读取 tdd.get_tdx_Exp_day_to_df 完整日线并输出 chart_mode='day' 绘图字典。"""
        c6 = norm_code6(code)
        today_s = datetime.datetime.now().strftime("%Y-%m-%d")
        req_dl = max(30, int(dl))
        ckey = (c6, today_s, req_dl)
        with self._lock:
            self._prune_stale_day_caches_locked(today_s)
            df_raw = self._daily_kline_cache.get(ckey)

        if df_raw is None:
            try:
                if self._daily_loader is not None:
                    df_raw = self._daily_loader(c6, req_dl, True)
                else:
                    from JSONData import tdx_data_Day as tdd
                    df_raw = tdd.get_tdx_Exp_day_to_df(c6, dl=req_dl, fastohlc=False)
            except Exception as exc:
                logger.debug("[RamdiskTdxDataFeed] 日线K线 %s 加载失败: %s", c6, exc)
                return {}
            if df_raw is not None and not df_raw.empty:
                with self._lock:
                    self._daily_kline_cache[ckey] = df_raw

        df = _normalize_tdd_daily_df(df_raw) if (df_raw is not None and not df_raw.empty) else pd.DataFrame()
        if df.empty:
            return {}

        dates = df["_date_str"].tolist()
        opens = pd.to_numeric(df["open"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        highs = pd.to_numeric(df["high"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        lows = pd.to_numeric(df["low"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        closes = pd.to_numeric(df["close"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        vols = pd.to_numeric(df["vol"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        amts = (
            pd.to_numeric(df["amount"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            if "amount" in df.columns
            else closes * vols
        )

        # 量纲校验
        valid_m = (vols > 0) & (amts > 0) & (closes > 0)
        if np.any(valid_m):
            svw = amts[valid_m][-1] / vols[valid_m][-1]
            sc = closes[valid_m][-1]
            if svw > sc * 20.0:
                amts = amts / 100.0
            elif svw < sc * 0.05:
                amts = amts * 100.0

        # 融合当日实时报价更新最后一根 K 线
        if isinstance(live_quote, dict) and safe_float(live_quote.get("price", 0.0)) > 0.0:
            q_d = str(live_quote.get("trade_date", today_s))[:10]
            q_p = safe_float(live_quote.get("price", 0.0))
            q_o = safe_float(live_quote.get("open", q_p)) or q_p
            q_h = max(q_p, safe_float(live_quote.get("high", q_p)))
            q_l = min(q_p, safe_float(live_quote.get("low", q_p)) or q_p)
            q_v = max(0.0, safe_float(live_quote.get("vol_shares", 0.0)))
            q_a = max(0.0, safe_float(live_quote.get("amount_yuan", 0.0)))
            if dates and dates[-1] == q_d:
                opens[-1] = q_o
                highs[-1] = max(highs[-1], q_h)
                lows[-1] = min(lows[-1], q_l) if lows[-1] > 0 else q_l
                closes[-1] = q_p
                if q_v > vols[-1]:
                    vols[-1] = q_v
                if q_a > amts[-1]:
                    amts[-1] = q_a
            elif dates and q_d > dates[-1]:
                dates.append(q_d)
                opens = np.append(opens, q_o)
                highs = np.append(highs, q_h)
                lows = np.append(lows, q_l)
                closes = np.append(closes, q_p)
                vols = np.append(vols, q_v)
                amts = np.append(amts, q_a)

        n = len(closes)
        cs = pd.Series(closes)
        ma5 = cs.rolling(5, min_periods=1).mean().to_numpy(dtype=float)
        ma10 = cs.rolling(10, min_periods=1).mean().to_numpy(dtype=float)
        ma20 = cs.rolling(20, min_periods=1).mean().to_numpy(dtype=float)

        # 精确滚动 5V / 20V
        sa = pd.Series(amts)
        sv = pd.Series(vols)
        v5_curve = (sa.rolling(5, min_periods=1).sum() / sv.rolling(5, min_periods=1).sum().replace(0, np.nan)).fillna(cs).to_numpy(dtype=float)
        v20_curve = (sa.rolling(20, min_periods=1).sum() / sv.rolling(20, min_periods=1).sum().replace(0, np.nan)).fillna(cs).to_numpy(dtype=float)

        # OBV / MAOBV(30)
        obv = np.zeros(n, dtype=float)
        for i in range(1, n):
            if closes[i] > closes[i - 1]:
                obv[i] = obv[i - 1] + vols[i]
            elif closes[i] < closes[i - 1]:
                obv[i] = obv[i - 1] - vols[i]
            else:
                obv[i] = obv[i - 1]
        maobv = pd.Series(obv).rolling(30, min_periods=1).mean().to_numpy(dtype=float)

        def _col_list(name: str, is_int: bool = False) -> List[Any]:
            if name not in df.columns:
                return ([0] * n) if is_int else ([0.0] * n)
            arr = pd.to_numeric(df[name], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            if len(arr) < n:
                arr = np.pad(arr, (0, n - len(arr)), mode="edge")
            elif len(arr) > n:
                arr = arr[-n:]
            return [int(round(x)) for x in arr] if is_int else arr.tolist()

        td_buys = _col_list("td_buy", is_int=True)
        td_sells = _col_list("td_sell", is_int=True)
        turnovers = _col_list("ratio1", is_int=False)
        ch_upper = _col_list("ch_upper", is_int=False)
        ch_lower = _col_list("ch_lower", is_int=False)

        # 持仓买入点 + 九转高位/破 MA5&5V 警示
        chart_signals: List[Dict[str, Any]] = []
        if pos is not None and getattr(pos, "buy_date", "") and float(getattr(pos, "cost_price", 0.0) or 0.0) > 0:
            bd = str(pos.buy_date)[:10]
            if bd in dates:
                bi = dates.index(bd)
                chart_signals.append({
                    "idx": bi, "price": float(pos.cost_price),
                    "kind": "BUY_REAL", "label": f"B {pos.cost_price:.2f}",
                    "reason": f"持仓买入 {bd} 成本 {pos.cost_price:.2f}",
                })
        for i in range(n):
            if td_sells[i] in (8, 9):
                chart_signals.append({
                    "idx": i, "price": float(highs[i]),
                    "kind": "SELL_S1", "label": f"卖{td_sells[i]}",
                    "reason": f"{dates[i]} 神奇九转高点 卖{td_sells[i]}",
                })
            elif td_buys[i] in (8, 9):
                chart_signals.append({
                    "idx": i, "price": float(lows[i]),
                    "kind": "BUY_SIG", "label": f"买{td_buys[i]}",
                    "reason": f"{dates[i]} 神奇九转低点 买{td_buys[i]}",
                })

        from ats.execution_follow.contracts import resolve_cn_stock_name
        return {
            "chart_mode": "day",
            "code": c6,
            "name": resolve_cn_stock_name(c6, getattr(pos, "name", "") if pos else ""),
            "dates": dates,
            "hhmms": [""] * n,
            "opens": opens.tolist(),
            "highs": highs.tolist(),
            "lows": lows.tolist(),
            "prices": closes.tolist(),
            "closes": closes.tolist(),
            "vwaps": v5_curve.tolist(),
            "v3_curve": ma5.tolist(),
            "v5_curve": v5_curve.tolist(),
            "v20_curve": v20_curve.tolist(),
            "ma5": ma5.tolist(),
            "ma10": ma10.tolist(),
            "ma20": ma20.tolist(),
            "ch_upper": ch_upper,
            "ch_lower": ch_lower,
            "volumes": vols.tolist(),
            "obvs": obv.tolist(),
            "maobvs": maobv.tolist(),
            "td_buys": td_buys,
            "td_sells": td_sells,
            "turnovers": turnovers,
            "td_sell": int(td_sells[-1]) if td_sells else 0,
            "td_buy": int(td_buys[-1]) if td_buys else 0,
            "turnover_pct": float(turnovers[-1]) if turnovers else 0.0,
            "virtual_turnover_ratio": 1.0,
            "support_today": float(ch_lower[-1]) if ch_lower else 0.0,
            "resist_today": float(ch_upper[-1]) if ch_upper else 0.0,
            "chart_signals": chart_signals,
            "day_boxes": [],
            "trend_arrows": [],
        }

    @property
    def last_tdx_error(self) -> str:
        return self._last_tdx_error
