# -*- coding: utf-8 -*-
"""
ats/execution_follow/feature_engine.py
--------------------------------------
O(1) 增量多日 VWAP (VW/3V/5V/10V/20V) + 反抽受阻状态机(黄圈) +
因果波峰递降检测 + 归一化虚拟换手比 + 连续 OBV(30)/MAOBV(30) 背离引擎。

设计目标：
- 仅跟踪持仓与自选池（K <= 30 只标的），单帧耗时 p95 < 2.0 ms；
- 严格因果，绝不偷看未来 K 线；
- 绝不用 0 或昨日均价静默冒充今日有效 VWAP。
"""

from __future__ import annotations

import collections
import datetime
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

from ats.execution_follow.contracts import (
    FRESH_LIVE_TDX,
    FRESH_MISSING,
    FRESH_RAMDISK,
    FRESH_STALE,
    DailyContext,
    FollowPositionState,
    IntradayBar,
    MultiDayVWAPFeatures,
    is_valid_stock_name,
    norm_code6,
    resolve_cn_stock_name,
    safe_float,
)


def _get_work_time_ratio(now_dt: Optional[datetime.datetime] = None) -> float:
    """复用系统 cct.get_work_time_ratio，缺失时按 A 股 240 分钟交易时段安全计算。"""
    try:
        from JohnsonUtil import commonTips as cct
        r = float(cct.get_work_time_ratio(resample="d", now_time=now_dt) or 0.0)
        if 0.0 < r <= 1.0:
            return r
    except Exception:
        pass
    dt = now_dt or datetime.datetime.now()
    mins = dt.hour * 60 + dt.minute
    if mins <= 9 * 60 + 30:
        return 0.02
    if mins <= 11 * 60 + 30:
        elapsed = mins - (9 * 60 + 30)
    elif mins < 13 * 60:
        elapsed = 120
    elif mins <= 15 * 60:
        elapsed = 120 + (mins - 13 * 60)
    else:
        elapsed = 240
    return max(0.02, min(1.0, elapsed / 240.0))


@dataclass
class _StockTrackBuffer:
    code: str
    name: str = ""
    trade_date: str = ""
    daily: Optional[DailyContext] = None
    hist_bars: List[IntradayBar] = field(default_factory=list)   # 近 3~5 日分时（含 VW/OBV）
    today_bars: Deque[IntradayBar] = field(default_factory=lambda: collections.deque(maxlen=260))

    # 反抽 VWAP 受阻状态机（对应图2两个黄圈）
    reject_state: str = "ABOVE"           # ABOVE | BELOW_ARMED | TOUCHING_VW
    below_arm_bars: int = 0
    above_reclaim_bars: int = 0
    rebound_peak: float = 0.0
    rebound_vol_sum: float = 0.0
    rebound_vol_cnt: int = 0
    rebound_avg_vol: float = 1.0
    last_rebound_vol_ratio: float = 1.0
    vwap_reject_count: int = 0
    last_reject_price: float = 0.0
    last_reject_hhmm: str = ""
    reject_markers: List[Tuple[str, float, float]] = field(default_factory=list)

    # 因果波峰检测（右邻确认 3 根 bar）
    peaks: Deque[Tuple[str, float, float]] = field(default_factory=lambda: collections.deque(maxlen=20))  # (hhmm, price, obv)
    lower_high_count: int = 0
    last_confirmed_peak_idx: int = -1

    # 连续 OBV(30) 状态
    obv_val: float = 0.0
    obv_window: Deque[float] = field(default_factory=lambda: collections.deque(maxlen=30))
    obv_sum: float = 0.0
    prev_bar_close: float = 0.0
    minutes_above_vw: int = 0
    minutes_below_vw: int = 0
    cum_bar_vol: float = 0.0
    cum_bar_amt: float = 0.0
    last_quote_vol: float = 0.0
    last_quote_amt: float = 0.0
    last_hhmm: str = ""
    last_feat: Optional[MultiDayVWAPFeatures] = None


class IncrementalVWAPFeatureEngine:
    """线程安全的增量多日 VWAP + 量/换手/OBV 实时特征计算引擎。"""

    def __init__(self, obv_ma_period: int = 30):
        self._lock = threading.RLock()
        self._obv_period = max(5, int(obv_ma_period))
        self._buffers: Dict[str, _StockTrackBuffer] = {}
        self._latencies_ms: Deque[float] = collections.deque(maxlen=120)

    def set_daily_context(self, code: str, daily: DailyContext) -> None:
        c6 = norm_code6(code)
        with self._lock:
            buf = self._buffers.setdefault(c6, _StockTrackBuffer(code=c6))
            buf.daily = daily

    def seed_multiday_bars(
        self,
        code: str,
        bars: List[IntradayBar],
        *,
        trade_date: Optional[str] = None,
        preserve_today_if_missing: bool = True,
    ) -> None:
        """
        灌入近 3~20 日分时基线（来自 RAMDisk pkl / sina_h5 / TDX 1m），
        预计算连续 OBV(30)/MAOBV(30) 与每日 VWAP，供盘中增量衔接和微缩图绘制。
        自动保护已有的当日更完整分时，绝不被缺失当日的多日包清空！
        """
        c6 = norm_code6(code)
        now_day = datetime.datetime.now().strftime("%Y-%m-%d")
        if not bars:
            return
        with self._lock:
            buf = self._buffers.setdefault(c6, _StockTrackBuffer(code=c6))
            existing_today = list(buf.today_bars)
            existing_td = buf.trade_date

            merged_input = list(bars)
            if preserve_today_if_missing and existing_today and existing_td:
                incoming_td_cnt = sum(1 for b in merged_input if b.date == existing_td)
                if incoming_td_cnt < len(existing_today):
                    merged_input = [b for b in merged_input if b.date != existing_td] + existing_today

            all_dates = {b.date for b in merged_input if b.date}
            if trade_date:
                today_s = trade_date
            elif now_day in all_dates:
                today_s = now_day
            elif existing_today and existing_td in all_dates:
                today_s = existing_td
            else:
                today_s = max(all_dates) if all_dates else now_day

            buf.hist_bars.clear()
            buf.today_bars.clear()
            buf.obv_window = collections.deque(maxlen=self._obv_period)
            buf.obv_sum = 0.0
            buf.obv_val = 0.0
            buf.prev_bar_close = 0.0
            self._reset_intraday_fsm(buf, today_s)

            # 按 (date, hhmm) 去重保最新，避免重复分钟柱
            dedup_map: Dict[Tuple[str, str], IntradayBar] = {}
            for b in sorted(merged_input, key=lambda x: (x.date, x.hhmm, x.ts)):
                dedup_map[(b.date, b.hhmm)] = b
            sorted_bars = sorted(dedup_map.values(), key=lambda x: (x.date, x.hhmm, x.ts))

            day_pv = 0.0
            day_vol = 0.0
            cur_day = ""
            for b in sorted_bars:
                if b.date != cur_day:
                    day_pv = 0.0
                    day_vol = 0.0
                    cur_day = b.date
                amt = b.amount if b.amount > 0.0 else (b.close * b.volume)
                day_pv += amt
                day_vol += max(0.0, b.volume)
                vw = (day_pv / day_vol) if day_vol > 0.0 else b.close
                obv, maobv = self._push_obv(buf, b.close, max(0.0, b.volume))
                nb = IntradayBar(
                    ts=b.ts, date=b.date, hhmm=b.hhmm,
                    open=b.open, high=b.high, low=b.low, close=b.close,
                    volume=max(0.0, b.volume), amount=amt,
                    vwap=vw, obv=obv, maobv=maobv,
                )
                buf.hist_bars.append(nb)
                if b.date == today_s:
                    buf.today_bars.append(nb)
                    buf.cum_bar_vol += max(0.0, b.volume)
                    buf.cum_bar_amt += amt
                    self._step_intraday_fsm(buf, nb)

            if buf.today_bars:
                buf.last_hhmm = buf.today_bars[-1].hhmm
                buf.last_quote_vol = buf.cum_bar_vol
                buf.last_quote_amt = buf.cum_bar_amt

            # 限制历史绘图点长度防内存膨胀（支持 10日/20日 分时）
            if len(buf.hist_bars) > 2400:
                buf.hist_bars = buf.hist_bars[-2400:]

    def _reset_intraday_fsm(self, buf: _StockTrackBuffer, trade_date: str) -> None:
        buf.trade_date = trade_date
        buf.reject_state = "ABOVE"
        buf.below_arm_bars = 0
        buf.above_reclaim_bars = 0
        buf.rebound_peak = 0.0
        buf.rebound_vol_sum = 0.0
        buf.rebound_vol_cnt = 0
        buf.last_rebound_vol_ratio = 1.0
        buf.vwap_reject_count = 0
        buf.last_reject_price = 0.0
        buf.last_reject_hhmm = ""
        buf.reject_markers.clear()
        buf.peaks.clear()
        buf.lower_high_count = 0
        buf.last_confirmed_peak_idx = -1
        buf.minutes_above_vw = 0
        buf.minutes_below_vw = 0
        buf.cum_bar_vol = 0.0
        buf.cum_bar_amt = 0.0
        buf.last_quote_vol = 0.0
        buf.last_quote_amt = 0.0
        buf.last_hhmm = ""

    def _push_obv(self, buf: _StockTrackBuffer, close: float, bar_vol: float) -> Tuple[float, float]:
        if buf.prev_bar_close > 0.0:
            if close > buf.prev_bar_close:
                buf.obv_val += bar_vol
            elif close < buf.prev_bar_close:
                buf.obv_val -= bar_vol
        buf.prev_bar_close = close
        if len(buf.obv_window) == buf.obv_window.maxlen:
            buf.obv_sum -= buf.obv_window[0]
        buf.obv_window.append(buf.obv_val)
        buf.obv_sum += buf.obv_val
        maobv = buf.obv_sum / len(buf.obv_window) if buf.obv_window else buf.obv_val
        return buf.obv_val, maobv

    def _step_intraday_fsm(self, buf: _StockTrackBuffer, bar: IntradayBar) -> None:
        vw = bar.vwap
        c = bar.close
        if vw <= 0.0 or c <= 0.0:
            return

        # 连续站上 / 跌破 VWAP 分钟计数
        if c >= vw:
            buf.minutes_above_vw += 1
            buf.minutes_below_vw = 0
        else:
            buf.minutes_below_vw += 1
            buf.minutes_above_vw = 0

        # 更新基准均量
        if len(buf.today_bars) >= 5:
            vols = [b.volume for b in list(buf.today_bars)[-20:] if b.volume > 0]
            if vols:
                buf.rebound_avg_vol = sum(vols) / len(vols)

        # 黄圈反抽 VWAP 受阻状态机（严格因果）
        break_line = vw * 0.9985
        approach_line = vw * 0.9975
        reclaim_line = vw * 1.0025

        if buf.reject_state == "ABOVE":
            if c < break_line:
                buf.below_arm_bars += 1
                if buf.below_arm_bars >= 2:
                    buf.reject_state = "BELOW_ARMED"
                    buf.above_reclaim_bars = 0
            else:
                buf.below_arm_bars = 0
        elif buf.reject_state == "BELOW_ARMED":
            if c >= approach_line:
                buf.reject_state = "TOUCHING_VW"
                buf.rebound_peak = max(bar.high, c)
                buf.rebound_vol_sum = max(0.0, bar.volume)
                buf.rebound_vol_cnt = 1
                buf.above_reclaim_bars = 1 if c >= reclaim_line else 0
        elif buf.reject_state == "TOUCHING_VW":
            if c >= reclaim_line:
                buf.above_reclaim_bars += 1
                if buf.above_reclaim_bars >= 3:
                    # 有效收复站稳 VWAP
                    buf.reject_state = "ABOVE"
                    buf.below_arm_bars = 0
                    return
            else:
                buf.above_reclaim_bars = 0

            buf.rebound_peak = max(buf.rebound_peak, bar.high, c)
            buf.rebound_vol_sum += max(0.0, bar.volume)
            buf.rebound_vol_cnt += 1

            # 触碰压制带后再度回落超 0.30% 且跌破 break_line -> 确认一次受阻黄圈！
            if c < buf.rebound_peak * 0.9970 and c < break_line:
                avg_reb_v = buf.rebound_vol_sum / max(1, buf.rebound_vol_cnt)
                v_ratio = (avg_reb_v / buf.rebound_avg_vol) if buf.rebound_avg_vol > 0 else 1.0
                buf.last_rebound_vol_ratio = round(v_ratio, 2)
                buf.vwap_reject_count += 1
                buf.last_reject_price = round(buf.rebound_peak, 3)
                buf.last_reject_hhmm = bar.hhmm
                buf.reject_markers.append((bar.hhmm, round(buf.rebound_peak, 3), round(v_ratio, 2)))
                buf.reject_state = "BELOW_ARMED"

        # 因果波峰检测（左右各 2 根 bar 确认，绝不偷看未来）
        tb = buf.today_bars
        n = len(tb)
        if n >= 5:
            cand_idx = n - 3
            if cand_idx > buf.last_confirmed_peak_idx:
                p_prev2 = tb[cand_idx - 2].high
                p_prev1 = tb[cand_idx - 1].high
                p_mid = tb[cand_idx].high
                p_next1 = tb[cand_idx + 1].high
                p_next2 = tb[cand_idx + 2].high
                if p_mid >= p_prev1 and p_mid >= p_prev2 and p_mid > p_next1 and p_mid >= p_next2:
                    if buf.peaks and p_mid < buf.peaks[-1][1] * 0.9980:
                        buf.lower_high_count += 1
                    elif buf.peaks and p_mid > buf.peaks[-1][1] * 1.0020:
                        buf.lower_high_count = 0
                    buf.peaks.append((tb[cand_idx].hhmm, p_mid, tb[cand_idx].obv))
                    buf.last_confirmed_peak_idx = cand_idx

    def update_quote(
        self,
        quote: Dict[str, Any],
        *,
        freshness: str = FRESH_LIVE_TDX,
        now_ts: Optional[float] = None,
    ) -> MultiDayVWAPFeatures:
        """
        单股 O(1) 实时增量更新并输出完整 MultiDayVWAPFeatures。
        quote 契约：{code, name, trade_date, hhmm_int, price, open, high, low, prev_close, vol_shares, amount_yuan, vwap}
        """
        t0 = time.perf_counter()
        c6 = norm_code6(quote.get("code", ""))
        now_dt = datetime.datetime.fromtimestamp(now_ts) if now_ts else datetime.datetime.now()
        trade_date = str(quote.get("trade_date") or now_dt.strftime("%Y-%m-%d"))[:10]
        hhmm_int = int(quote.get("hhmm_int") or (now_dt.hour * 100 + now_dt.minute))
        hhmm_str = f"{hhmm_int // 100:02d}:{hhmm_int % 100:02d}"

        price = safe_float(quote.get("price", 0.0))
        if price <= 0.0:
            return MultiDayVWAPFeatures(
                code=c6,
                name=str(quote.get("name", "") or ""),
                trade_date=trade_date,
                hhmm_int=hhmm_int,
                freshness=FRESH_MISSING,
                is_valid=False,
                data_note="无效价格(<=0)",
            )

        with self._lock:
            buf = self._buffers.setdefault(c6, _StockTrackBuffer(code=c6))
            raw_nm = quote.get("name")
            if is_valid_stock_name(raw_nm, c6):
                buf.name = str(raw_nm).strip()
            elif not is_valid_stock_name(buf.name, c6):
                buf.name = resolve_cn_stock_name(c6)
            if buf.trade_date != trade_date:
                self._reset_intraday_fsm(buf, trade_date)

            op = safe_float(quote.get("open", price)) or price
            hi = safe_float(quote.get("high", price)) or price
            lo = safe_float(quote.get("low", price)) or price
            daily = buf.daily
            prev_c = safe_float(quote.get("prev_close", 0.0)) or (daily.prev_close if daily else 0.0)
            vol_cum = max(0.0, safe_float(quote.get("vol_shares", 0.0)))
            amt_cum = max(0.0, safe_float(quote.get("amount_yuan", 0.0)))
            q_vw = safe_float(quote.get("vwap", 0.0))

            # 若外部直接给当日有效 vwap，校验在 [low*0.95, high*1.05] 内
            if q_vw > 0.0 and hi > 0.0 and lo > 0.0 and (lo * 0.95 <= q_vw <= hi * 1.05):
                vw_today = q_vw
            elif vol_cum > 0.0 and amt_cum > 0.0:
                cand_vw = amt_cum / vol_cum
                vw_today = cand_vw if (lo * 0.95 <= cand_vw <= hi * 1.05) else 0.0
            else:
                vw_today = 0.0

            if vw_today <= 0.0:
                # 严禁静默用 0 或昨日均价伪造当日 VWAP；显式标为 STALE/无效
                return MultiDayVWAPFeatures(
                    code=c6,
                    name=buf.name or c6,
                    trade_date=trade_date,
                    hhmm_int=hhmm_int,
                    freshness=FRESH_STALE,
                    is_valid=False,
                    price=price, open=op, high=hi, low=lo, prev_close=prev_c,
                    daily=daily,
                    data_note="缺少有效当日成交额/量计算 VWAP",
                )

            # 更新 1 分钟环形缓冲与 FSM（同分钟原地刷新极值，跨分钟推新 bar；严禁盘后生成 22:05 假柱）
            is_after_close = (hhmm_int > 1500)
            is_before_open = (hhmm_int < 925)
            bar_hhmm = "15:00" if is_after_close else hhmm_str

            d_vol = max(0.0, vol_cum - buf.last_quote_vol) if vol_cum >= buf.last_quote_vol and buf.last_quote_vol > 0 else 0.0
            d_amt = max(0.0, amt_cum - buf.last_quote_amt) if amt_cum >= buf.last_quote_amt and buf.last_quote_amt > 0 else 0.0
            if vol_cum > buf.last_quote_vol:
                buf.last_quote_vol = vol_cum
            if amt_cum > buf.last_quote_amt:
                buf.last_quote_amt = amt_cum

            if is_before_open:
                pass
            elif is_after_close and buf.today_bars:
                last_b = buf.today_bars[-1]
                last_b.close = price
                if vw_today > 0.0:
                    last_b.vwap = vw_today
            elif buf.today_bars and buf.last_hhmm == bar_hhmm:
                last_b = buf.today_bars[-1]
                last_b.high = max(last_b.high, price, hi if hi == price else last_b.high)
                last_b.low = min(last_b.low, price, lo if lo == price else last_b.low)
                last_b.close = price
                last_b.volume += d_vol
                last_b.amount += d_amt
                last_b.vwap = vw_today
            else:
                bar_vol = d_vol if d_vol > 0.0 else (vol_cum / max(1, len(buf.today_bars) + 1) * 0.25 if vol_cum > 0 else 0.0)
                obv_v, maobv_v = self._push_obv(buf, price, bar_vol)
                nb = IntradayBar(
                    ts=now_ts or now_dt.timestamp(),
                    date=trade_date, hhmm=bar_hhmm,
                    open=price, high=price, low=price, close=price,
                    volume=bar_vol, amount=d_amt or (price * bar_vol),
                    vwap=vw_today, obv=obv_v, maobv=maobv_v,
                )
                buf.today_bars.append(nb)
                buf.last_hhmm = bar_hhmm
                self._step_intraday_fsm(buf, nb)

            feat = self._compute_features_locked(
                buf, trade_date=trade_date, hhmm_int=hhmm_int, freshness=freshness,
                price=price, op=op, hi=hi, lo=lo, prev_c=prev_c,
                vw_today=vw_today, vol_cum=vol_cum, amt_cum=amt_cum, now_dt=now_dt,
            )
            buf.last_feat = feat

        self._latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        return feat

    def _compute_features_locked(
        self,
        buf: _StockTrackBuffer,
        *,
        trade_date: str,
        hhmm_int: int,
        freshness: str,
        price: float,
        op: float,
        hi: float,
        lo: float,
        prev_c: float,
        vw_today: float,
        vol_cum: float,
        amt_cum: float,
        now_dt: datetime.datetime,
    ) -> MultiDayVWAPFeatures:
        daily = buf.daily
        # O(1) 合成多日精确 VWAP：V_k = (hist_pv[k-1] + today_amt) / (hist_vol[k-1] + today_vol)
        today_vol = vol_cum if vol_cum > 0 else buf.cum_bar_vol
        today_amt = amt_cum if amt_cum > 0 else (vw_today * today_vol if today_vol > 0 else 0.0)

        def _multi_v(k_prev: int) -> float:
            if not daily or not daily.is_valid:
                return 0.0
            hpv = daily.hist_pv_by_k.get(k_prev, 0.0)
            hv = daily.hist_vol_by_k.get(k_prev, 0.0)
            tv = hv + today_vol
            if tv <= 0.0:
                return 0.0
            return (hpv + today_amt) / tv

        v3 = _multi_v(2)
        v5 = _multi_v(4)
        v10 = _multi_v(9)
        v20 = _multi_v(19)

        # 斜率
        tb = buf.today_bars
        vw_slope_5m = 0.0
        vw_slope_15m = 0.0
        if len(tb) >= 5 and tb[-5].vwap > 0:
            vw_slope_5m = (vw_today - tb[-5].vwap) / tb[-5].vwap * 100.0
        if len(tb) >= 15 and tb[-15].vwap > 0:
            vw_slope_15m = (vw_today - tb[-15].vwap) / tb[-15].vwap * 100.0
        elif len(tb) >= 6 and tb[0].vwap > 0:
            vw_slope_15m = (vw_today - tb[0].vwap) / tb[0].vwap * 100.0

        prev_vw = daily.prev_vwap if (daily and daily.prev_vwap > 0) else 0.0
        v3_slope = ((vw_today - v3) / v3 * 100.0) if (v3 > 0 and vw_today > 0) else 0.0
        v5_slope = ((v3 - v5) / v5 * 100.0) if (v5 > 0 and v3 > 0) else 0.0

        day_pct = ((price / prev_c - 1.0) * 100.0) if prev_c > 0 else 0.0
        vwap_bias = ((price / vw_today - 1.0) * 100.0) if vw_today > 0 else 0.0
        v3_bias = ((price / v3 - 1.0) * 100.0) if v3 > 0 else 0.0
        v5_bias = ((price / v5 - 1.0) * 100.0) if v5 > 0 else 0.0

        band_vals = [x for x in (v3, v5, v10, v20) if x > 0.0]
        if len(band_vals) >= 2 and price > 0.0:
            band_spread = (max(band_vals) - min(band_vals)) / price * 100.0
        else:
            band_spread = 0.0

        is_bull_stack = (v3 > 0 and v5 > 0 and vw_today >= v3 * 0.999 and v3 >= v5 * 0.999 and vw_slope_15m >= -0.01)
        is_bear_stack = (v3 > 0 and v5 > 0 and price < v5 * 0.998 and vw_today < v3 * 0.999 and v3 < v5 * 0.999)

        dd_from_high = ((hi - price) / hi * 100.0) if hi > 0.0 and hi > price else 0.0

        # 实时换手与时间归一化虚拟换手比
        cap = daily.capital_shares if daily else 0.0
        turnover_pct = (today_vol / cap * 100.0) if (cap > 0.0 and today_vol > 0.0) else 0.0
        work_ratio = _get_work_time_ratio(now_dt)
        avg_turn = daily.avg_turnover_5d if daily else 0.0
        if avg_turn > 0.0 and turnover_pct > 0.0:
            virt_turn = (turnover_pct / work_ratio) / avg_turn
        elif daily and daily.avg_vol_5d > 0.0 and today_vol > 0.0:
            virt_turn = (today_vol / work_ratio) / daily.avg_vol_5d
        else:
            virt_turn = 1.0

        # 分时连续 OBV(30) / MAOBV(30) 与顶背离
        obv_now = buf.obv_val
        maobv_now = (buf.obv_sum / len(buf.obv_window)) if buf.obv_window else obv_now
        obv_slope_5m = 0.0
        if len(tb) >= 5:
            obv_prev = tb[-5].obv
            denom = max(abs(obv_prev), abs(maobv_now), 1.0)
            obv_slope_5m = (obv_now - obv_prev) / denom * 100.0
        obv_below = obv_now < maobv_now

        # OBV 顶背离：当前价或近期波峰创高但 OBV 未同步创高且跌破/拐头向下
        obv_top_div = False
        if len(buf.peaks) >= 2:
            _, p1, o1 = buf.peaks[-2]
            _, p2, o2 = buf.peaks[-1]
            if p2 >= p1 * 0.998 and o2 < o1 * 0.995 and (obv_below or obv_slope_5m < 0.0):
                obv_top_div = True
        elif hi > 0.0 and price >= hi * 0.985 and obv_below and obv_slope_5m < -0.5:
            obv_top_div = True

        return MultiDayVWAPFeatures(
            code=buf.code,
            name=buf.name or buf.code,
            trade_date=trade_date,
            hhmm_int=hhmm_int,
            freshness=freshness,
            is_valid=True,
            price=price,
            open=op,
            high=hi,
            low=lo,
            prev_close=prev_c,
            day_pct=day_pct,
            vw_today=vw_today,
            vw_prev=prev_vw,
            v3=v3,
            v5=v5,
            v10=v10,
            v20=v20,
            vw_slope_5m=vw_slope_5m,
            vw_slope_15m=vw_slope_15m,
            v3_slope=v3_slope,
            v5_slope=v5_slope,
            vwap_bias_pct=vwap_bias,
            v3_bias_pct=v3_bias,
            v5_bias_pct=v5_bias,
            band_spread_pct=band_spread,
            is_bull_stack=is_bull_stack,
            is_bear_stack=is_bear_stack,
            minutes_above_vw=buf.minutes_above_vw,
            minutes_below_vw=buf.minutes_below_vw,
            vwap_reject_count=buf.vwap_reject_count,
            last_reject_price=buf.last_reject_price,
            last_reject_hhmm=buf.last_reject_hhmm,
            lower_high_count=buf.lower_high_count,
            higher_low_confirmed=(buf.lower_high_count == 0 and buf.minutes_above_vw >= 5),
            drawdown_from_day_high_pct=dd_from_high,
            turnover_pct=turnover_pct,
            virtual_turnover_ratio=virt_turn,
            volume_ratio=virt_turn,
            rebound_vol_ratio=buf.last_rebound_vol_ratio,
            obv_val=obv_now,
            maobv_val=maobv_now,
            obv_slope_5m=obv_slope_5m,
            obv_below_maobv=obv_below,
            obv_top_divergence=obv_top_div,
            reject_markers=list(buf.reject_markers),
            daily=daily,
        )

    def get_last_features(self, code: str) -> Optional[MultiDayVWAPFeatures]:
        with self._lock:
            buf = self._buffers.get(norm_code6(code))
            return buf.last_feat if buf else None

    def get_mini_chart_payload(
        self,
        code: str,
        *,
        max_days: int = 5,
        max_bars: int = 2400,
        pos: Optional[FollowPositionState] = None,
        strategy: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        导出多日分时完整绘图数据：
        - 滚动多日 VWAP 曲线 v3_curve / v5_curve / v20_curve（每根 bar 严格因果合成，不再是死水平线）
        - 每日高低振幅箱体 day_boxes
        - 买卖点与力竭受阻标注 chart_signals（含 BUY_REAL / BUY_SIG / SELL_S1 / SELL_S2 / REJECT）
        - 破位下压斜箭头 trend_arrows
        """
        c6 = norm_code6(code)
        with self._lock:
            buf = self._buffers.get(c6)
            if not buf:
                return {}
            today_s = buf.trade_date
            hist_part = [b for b in buf.hist_bars if b.date != today_s]
            merged = hist_part + list(buf.today_bars)
            if not merged:
                return {}
            keep_days = sorted({b.date for b in merged})[-max(1, int(max_days)):]
            keep_set = set(keep_days)
            merged = [b for b in merged if b.date in keep_set]
            if len(merged) > max_bars:
                merged = merged[-max_bars:]
            feat = buf.last_feat
            daily = buf.daily
            disp_name = resolve_cn_stock_name(c6, buf.name, pos.name if pos else "")

        n = len(merged)
        prices = [b.close for b in merged]
        vwaps = [b.vwap for b in merged]
        volumes = [b.volume for b in merged]
        obvs = [b.obv for b in merged]
        maobvs = [b.maobv for b in merged]
        dates = [b.date for b in merged]
        hhmms = [b.hhmm for b in merged]

        # 1. 计算每日振幅箱体 day_boxes: [(start_idx, end_idx, date_str, day_high, day_low)]
        day_boxes: List[Tuple[int, int, str, float, float]] = []
        if n > 0:
            s_idx = 0
            cur_d = dates[0]
            d_hi = prices[0]
            d_lo = prices[0]
            for i in range(1, n):
                if dates[i] != cur_d:
                    day_boxes.append((s_idx, i - 1, cur_d, d_hi, d_lo))
                    s_idx = i
                    cur_d = dates[i]
                    d_hi = merged[i].high
                    d_lo = merged[i].low
                else:
                    d_hi = max(d_hi, merged[i].high, merged[i].close)
                    d_lo = min(d_lo, merged[i].low, merged[i].close)
            day_boxes.append((s_idx, n - 1, cur_d, d_hi, d_lo))

        # 2. 基于 DailyContext.recent_days_pv_vol 计算每一根 bar 的滚动 3V/5V/20V 曲线
        day_pv_map: Dict[str, Tuple[float, float]] = {}
        if daily and daily.recent_days_pv_vol:
            for d_s, amt_s, vol_s in daily.recent_days_pv_vol:
                if vol_s > 0.0 and amt_s > 0.0:
                    day_pv_map[d_s] = (amt_s, vol_s)
        # 用分时 bar 补充不在 tdd 历史内的日期（含当日）
        for s_i, e_i, d_s, _h, _l in day_boxes:
            if d_s not in day_pv_map:
                tot_a = sum(merged[j].amount for j in range(s_i, e_i + 1))
                tot_v = sum(merged[j].volume for j in range(s_i, e_i + 1))
                if tot_v > 0.0 and tot_a > 0.0:
                    day_pv_map[d_s] = (tot_a, tot_v)

        all_hist_days = sorted(day_pv_map.keys())
        v3_curve: List[float] = []
        v5_curve: List[float] = []
        v20_curve: List[float] = []

        # 预计算每个日期之前的 (pv, vol) 累积，确保盘中 O(1) 更新滚动多日 VWAP
        prior_pv_cache: Dict[str, Dict[int, Tuple[float, float]]] = {}
        for d_s in sorted(set(dates)):
            prev_days = [dd for dd in all_hist_days if dd < d_s]
            m: Dict[int, Tuple[float, float]] = {}
            for k_prev in (2, 4, 19):
                sub = prev_days[-k_prev:] if len(prev_days) >= k_prev else prev_days
                m[k_prev] = (
                    sum(day_pv_map[dd][0] for dd in sub),
                    sum(day_pv_map[dd][1] for dd in sub),
                )
            prior_pv_cache[d_s] = m

        cur_day = ""
        day_cum_a = 0.0
        day_cum_v = 0.0
        for b in merged:
            if b.date != cur_day:
                cur_day = b.date
                day_cum_a = 0.0
                day_cum_v = 0.0
            day_cum_a += b.amount if b.amount > 0.0 else (b.close * b.volume)
            day_cum_v += max(0.0, b.volume)
            pm = prior_pv_cache.get(cur_day, {})
            for target_list, k_prev in ((v3_curve, 2), (v5_curve, 4), (v20_curve, 19)):
                hpv, hv = pm.get(k_prev, (0.0, 0.0))
                tv = hv + day_cum_v
                target_list.append((hpv + day_cum_a) / tv if tv > 0.0 else b.vwap)

        # 3. 轻量因果买卖信号标注（每规则每日只标首触发点，确保图面清爽一眼看懂）
        chart_signals: List[Dict[str, Any]] = []
        trend_arrows: List[Tuple[int, float, int, float]] = []

        # 3.1 真实持仓买入成本定位
        if pos and pos.buy_date and pos.cost_price > 0.0:
            buy_idx = -1
            for i in range(n):
                if dates[i] == pos.buy_date:
                    buy_idx = i
            if buy_idx >= 0:
                chart_signals.append({
                    "idx": buy_idx,
                    "price": pos.cost_price,
                    "kind": "BUY_REAL",
                    "label": f"B {pos.cost_price:.2f}",
                    "reason": f"持仓买入 {pos.buy_date} 成本 {pos.cost_price:.2f}",
                })

        # 3.2 扫描每天的破 VW+3V 清仓点 / 两次反抽受阻黄圈点 / 连续下倾破位趋势箭头
        seen_day_kind: set[Tuple[str, str]] = set()
        reject_state = "ABOVE"
        below_arm = 0
        above_rec = 0
        reb_peak = 0.0
        day_reject_cnt = 0
        scan_day = ""
        below_vw_v3_run = 0
        day_peak_idx = 0
        day_peak_px = 0.0
        for i, b in enumerate(merged):
            if b.date != scan_day:
                scan_day = b.date
                reject_state = "ABOVE"
                below_arm = 0
                above_rec = 0
                reb_peak = 0.0
                day_reject_cnt = 0
                below_vw_v3_run = 0
                day_peak_idx = i
                day_peak_px = b.high
            if b.high >= day_peak_px:
                day_peak_px = b.high
                day_peak_idx = i

            vw = vwaps[i]
            v3i = v3_curve[i]
            c = prices[i]
            if vw <= 0.0:
                continue

            # 反抽受阻黄圈识别
            if reject_state == "ABOVE":
                if c < vw * 0.9985:
                    below_arm += 1
                    if below_arm >= 2:
                        reject_state = "BELOW_ARMED"
                else:
                    below_arm = 0
            elif reject_state == "BELOW_ARMED":
                if c >= vw * 0.9975:
                    reject_state = "TOUCHING"
                    reb_peak = max(b.high, c)
                    above_rec = 1 if c >= vw * 1.0025 else 0
            elif reject_state == "TOUCHING":
                if c >= vw * 1.0025:
                    above_rec += 1
                    if above_rec >= 3:
                        reject_state = "ABOVE"
                        below_arm = 0
                else:
                    above_rec = 0
                reb_peak = max(reb_peak, b.high, c)
                if c < reb_peak * 0.9970 and c < vw * 0.9985:
                    day_reject_cnt += 1
                    reject_state = "BELOW_ARMED"
                    if day_reject_cnt == 1 and (b.date, "REJECT") not in seen_day_kind:
                        seen_day_kind.add((b.date, "REJECT"))
                        chart_signals.append({
                            "idx": i, "price": reb_peak, "kind": "REJECT",
                            "label": "阻",
                            "reason": f"{b.date} {b.hhmm} 反抽VWAP({vw:.2f})受阻回落",
                        })
                    elif day_reject_cnt >= 2 and (b.date, "SELL_S1") not in seen_day_kind:
                        seen_day_kind.add((b.date, "SELL_S1"))
                        chart_signals.append({
                            "idx": i, "price": c, "kind": "SELL_S1",
                            "label": "减1/2",
                            "reason": f"{b.date} {b.hhmm} 反抽VWAP受阻第{day_reject_cnt}次，建议减半",
                        })

            # 破 VW+3V + OBV<MAOBV 清仓点 & 下压趋势箭头
            if c < vw * 0.9985 and v3i > 0.0 and c < v3i * 0.9985:
                below_vw_v3_run += 1
                if below_vw_v3_run >= 4 and obvs[i] < maobvs[i] and (b.date, "SELL_S2") not in seen_day_kind:
                    # 若有持仓，只在买入日之后标卖点
                    if not pos or not pos.buy_date or b.date > pos.buy_date:
                        seen_day_kind.add((b.date, "SELL_S2"))
                        chart_signals.append({
                            "idx": i, "price": c, "kind": "SELL_S2",
                            "label": "清仓",
                            "reason": f"{b.date} {b.hhmm} 破VW({vw:.2f})与3V({v3i:.2f})且OBV走弱，机械清仓",
                        })
                        if day_peak_idx < i and day_peak_px > c * 1.008:
                            trend_arrows.append((day_peak_idx, day_peak_px, i, c))
            else:
                below_vw_v3_run = 0

            # 买点标记（低位站稳 VW 与 3V 且 OBV>=MAOBV 且价格贴近 VW）
            if (
                (not pos or not pos.buy_date or b.date <= pos.buy_date)
                and (b.date, "BUY_SIG") not in seen_day_kind
                and v3i > 0.0
                and c >= vw
                and c >= v3i
                and c <= vw * 1.015
                and obvs[i] >= maobvs[i]
                and b.hhmm >= "14:00"
            ):
                seen_day_kind.add((b.date, "BUY_SIG"))
                chart_signals.append({
                    "idx": i, "price": c, "kind": "BUY_SIG",
                    "label": "买",
                    "reason": f"{b.date} {b.hhmm} 尾盘站稳VW({vw:.2f})+3V({v3i:.2f})且OBV强",
                })

        return {
            "chart_mode": "intraday",
            "days_count": len(day_boxes),
            "code": c6,
            "name": disp_name,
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
            "day_boxes": day_boxes,
            "chart_signals": chart_signals,
            "trend_arrows": trend_arrows,
            "v3": feat.v3 if feat else (v3_curve[-1] if v3_curve else 0.0),
            "v5": feat.v5 if feat else (v5_curve[-1] if v5_curve else 0.0),
            "v10": feat.v10 if feat else 0.0,
            "v20": feat.v20 if feat else (v20_curve[-1] if v20_curve else 0.0),
            "support_today": daily.support_today if daily else 0.0,
            "resist_today": daily.resist_today if daily else 0.0,
            "reversal_line": daily.reversal_line if daily else 0.0,
            "td_sell": daily.td_sell if daily else 0,
            "td_buy": daily.td_buy if daily else 0,
            "turnover_pct": feat.turnover_pct if feat else 0.0,
            "virtual_turnover_ratio": feat.virtual_turnover_ratio if feat else 1.0,
            "reject_markers": list(buf.reject_markers),
            "vwap_reject_count": buf.vwap_reject_count,
            "lower_high_count": buf.lower_high_count,
        }

    def get_latency_stats(self) -> Dict[str, float]:
        with self._lock:
            vals = sorted(self._latencies_ms)
        if not vals:
            return {"last_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
        n = len(vals)
        return {
            "last_ms": round(self._latencies_ms[-1], 3),
            "p50_ms": round(vals[int(n * 0.50)], 3),
            "p95_ms": round(vals[min(n - 1, int(n * 0.95))], 3),
            "max_ms": round(vals[-1], 3),
        }
