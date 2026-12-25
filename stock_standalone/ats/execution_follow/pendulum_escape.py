# -*- coding: utf-8 -*-
"""
ats/execution_follow/pendulum_escape.py
---------------------------------------
严格因果、零 IO 的「日线定位门禁 + 钟摆逃逸异动识别 + 波段状态机」统一引擎。

解决三大核心实盘痛点：
1. 告别无限刷屏买卖点：通过波段状态机 (FLAT -> LONG_T0 -> LONG_T1 -> REDUCED -> FLAT)
   与 A 股 T+1 约束，FLAT 空仓期绝不画卖点/受阻点，每波持仓最多一次 [减1/2] 和一次 [清仓]；
2. 告别强势主升误报卖点：is_strong_uptrend_pullback_shield() 保护均价线陡升、OBV 强、
   且远在 3V 之上的突破洗盘（如 002645 2026-12-25 10:29 封板前洗盘）；
3. 精准捕捉「钟摆逃逸」结构拐点：
   - E1_SHAKEOUT (🎯黄金坑逃逸)：均线/VWAP 低位粘合压缩后向下砸坑洗盘再放量拉回全收复（如 002645 12-24）；
   - E2_COMPRESS (🚀粘合突破)：极致窄幅压缩后温和放量突破多日均价带；
   - E3_BOTTOM_SNAP (⚡低位反包)：日线超跌/低位拐点处放量长下影反包并站稳 VW+3V+5V（如 002384 12-15）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ats.execution_follow.contracts import (
    DAILY_ZONE_HIGH_EXHAUSTION,
    DAILY_ZONE_LOW_REVERSAL,
    DailyContext,
    FollowPositionState,
    IntradayBar,
    is_wide_limit_board,
)


def is_strong_uptrend_pullback_shield(
    *,
    price: float,
    vw: float,
    v3: float,
    prev_close: float = 0.0,
    vw_slope_pct: float = 0.0,
    obv: float = 0.0,
    maobv: float = 0.0,
) -> bool:
    """
    强势突破洗盘盾：均价线明显上倾 + OBV 站上 MAOBV + 远在 3V 上方 + 当日涨幅 >= +2% 时，
    屏蔽常规 [阻]/[减1/2] 误报（避免 002645 12-25 封板前 10:29 被误洗出局）。
    """
    if price <= 0.0 or vw <= 0.0 or v3 <= 0.0:
        return False
    if obv < maobv:
        return False
    if price < v3 * 1.012:
        return False
    # 1. 主动上倾突破洗盘（VWAP 陡升且涨幅 >= +2%）
    if vw_slope_pct >= 0.025 and (prev_close <= 0.0 or price >= prev_close * 1.02):
        return True
    # 2. 高位强板横盘蓄势（均价与现价均 >= +3.5% 且显著高于 3V，防 002645 12-25 10:10~10:20 斜率走平误洗）
    if (
        prev_close > 0.0
        and vw >= prev_close * 1.035
        and price >= prev_close * 1.035
        and vw >= v3 * 1.015
        and vw_slope_pct >= -0.025
    ):
        return True
    return False


def detect_pendulum_escape_bar(
    *,
    price: float,
    day_high: float,
    day_low: float,
    vw: float,
    v3: float,
    v5: float,
    v20: float = 0.0,
    vw_slope_pct: float = 0.0,
    obv: float = 0.0,
    maobv: float = 0.0,
    hhmm: str = "14:30",
    vol_ratio: float = 1.0,
    d_info: Optional[Dict[str, Any]] = None,
    allow_intraday_strong: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    单点/单帧严格因果检测「钟摆逃逸」异动信号。
    d_info 为当日盘前已知的日线定位字典（来自 DailyContext.daily_positioning_by_date[date]）。
    """
    if price <= 0.0 or vw <= 0.0 or day_low <= 0.0 or day_high <= 0.0:
        return None

    di = d_info or {}
    td_sell = int(di.get("td_sell", 0) or 0)
    td_buy = int(di.get("td_buy", 0) or 0)
    b20_prev = float(di.get("bias20_prev_pct", 0.0) or 0.0)
    ma_spr = float(di.get("ma_spread_pct", 0.0) or 0.0)
    m20_slp = float(di.get("ma20_slope_5d_pct", 0.0) or 0.0)
    m5_p = float(di.get("ma5_prev", 0.0) or 0.0)
    m10_p = float(di.get("ma10_prev", 0.0) or 0.0)
    m20_p = float(di.get("ma20_prev", 0.0) or 0.0)
    zone = str(di.get("zone", "") or "")

    # ── 日线总闸门（一票否决高位追涨与九转末端） ──
    if td_sell >= 7 or b20_prev > 7.5 or zone == DAILY_ZONE_HIGH_EXHAUSTION:
        return None

    vwap_bias_pct = (price / vw - 1.0) * 100.0
    v5_bias_pct = ((price / v5 - 1.0) * 100.0) if v5 > 0.0 else 0.0
    if vwap_bias_pct > 2.2 or v5_bias_pct > 4.5:
        return None

    # 若 OBV 弱于 MAOBV，一票否决逃逸买点
    if obv < maobv:
        return None

    band_vals = [x for x in (v3, v5, v20) if x > 0.0]
    band_spread_pct = ((max(band_vals) - min(band_vals)) / price * 100.0) if len(band_vals) >= 2 else 99.0
    rebound_pct = (price - day_low) / max(day_low, 1e-6) * 100.0
    rng = max(day_high - day_low, 1e-6)
    close_pos = (price - day_low) / rng
    b20_cur = ((price / m20_p - 1.0) * 100.0) if m20_p > 0.0 else b20_prev

    anchors = [x for x in (m5_p, m10_p, m20_p, v3, v5, v20) if x > 0.0]
    min_anchor = min(anchors) if anchors else vw
    max_vw_anchor = max([x for x in (vw, v3, v5) if x > 0.0]) if (vw > 0 or v3 > 0 or v5 > 0) else vw

    is_tail = hhmm >= "14:00"
    is_strong_intraday = allow_intraday_strong and hhmm >= "10:15" and close_pos >= 0.80 and vol_ratio >= 1.50
    in_window = is_tail or is_strong_intraday
    if not in_window:
        return None

    has_daily = bool(di)
    spr_ok_e1 = (ma_spr <= 4.0) if has_daily else (band_spread_pct <= 3.5)
    spr_ok_e2 = (ma_spr <= 3.0 and band_spread_pct <= 2.8) if has_daily else (band_spread_pct <= 2.4)
    slp_ok_e1 = (m20_slp >= -2.8) if has_daily else True
    slp_ok_e2 = (m20_slp >= -1.8) if has_daily else True
    vr_ok = (vol_ratio <= 0.0) or (vol_ratio >= 1.20)
    reclaim_m20 = (m20_p <= 0.0) or (price >= m20_p * 0.992)

    # ── E1_SHAKEOUT：🎯黄金坑钟摆逃逸（002645 12-24 模板） ──
    if (
        spr_ok_e1
        and slp_ok_e1
        and day_low < min_anchor * 0.988
        and rebound_pct >= 2.2
        and close_pos >= 0.65
        and price >= vw * 0.998
        and (v3 <= 0.0 or price >= v3 * 0.998)
        and (v5 <= 0.0 or price >= v5 * 0.995)
        and reclaim_m20
        and vr_ok
    ):
        score = min(100, int(round(68 + min(15, rebound_pct * 2.0) + min(12, max(0.0, vol_ratio - 1.0) * 10) + (5 if is_tail else 0))))
        inval = round(min(v for v in (vw, v3 if v3 > 0 else vw) if v > 0) * 0.99, 2)
        return {
            "escape_type": "E1_SHAKEOUT",
            "label": "🎯逃逸",
            "title": "🎯黄金坑钟摆逃逸",
            "score": score,
            "invalidation_price": inval,
            "reason_cn": (
                f"压缩带(MA带宽{ma_spr:.2f}%/均价带{band_spread_pct:.2f}%)向下砸坑后拉起"
                f"{rebound_pct:.1f}%(收盘位{close_pos:.2f}), 收复VW/3V/5V且量比{vol_ratio:.2f}x、OBV强"
            ),
        }

    # ── E2_COMPRESS：🚀粘合蓄势突破逃逸 ──
    if (
        spr_ok_e2
        and slp_ok_e2
        and -1.5 <= b20_cur <= 4.5
        and price >= max_vw_anchor * 0.998
        and (v20 <= 0.0 or price >= v20 * 0.995)
        and 0.0 <= vwap_bias_pct <= 1.8
        and vw_slope_pct >= -0.01
        and close_pos >= 0.65
        and vr_ok
        and (is_tail or (allow_intraday_strong and hhmm >= "10:15" and vol_ratio >= 1.40))
    ):
        score = min(100, int(round(62 + min(15, (3.0 - min(ma_spr, band_spread_pct)) * 5.0) + min(12, max(0.0, vol_ratio - 1.0) * 8) + (5 if is_tail else 0))))
        inval = round(min(v for v in (vw, v3 if v3 > 0 else vw) if v > 0) * 0.992, 2)
        return {
            "escape_type": "E2_COMPRESS",
            "label": "🚀突破",
            "title": "🚀粘合蓄势突破",
            "score": score,
            "invalidation_price": inval,
            "reason_cn": (
                f"极窄压缩(MA带宽{ma_spr:.2f}%/均价带{band_spread_pct:.2f}%)突破站稳均价带"
                f"({max_vw_anchor:.2f}), VW乖离+{vwap_bias_pct:.2f}%, 量比{vol_ratio:.2f}x、OBV强"
            ),
        }

    # ── E3_BOTTOM_SNAP：⚡低位反包逃逸（002384 12-15 模板） ──
    is_bottom = (b20_prev <= -3.5) or (zone == DAILY_ZONE_LOW_REVERSAL) or (td_buy >= 5)
    if (
        has_daily
        and is_bottom
        and td_sell <= 3
        and rebound_pct >= 3.2
        and close_pos >= 0.78
        and price >= max_vw_anchor * 0.998
        and hhmm >= "14:20"
    ):
        score = min(100, int(round(60 + min(20, rebound_pct * 2.5) + min(10, abs(b20_prev) * 0.8))))
        inval = round(min(v for v in (vw, v3 if v3 > 0 else vw) if v > 0) * 0.99, 2)
        return {
            "escape_type": "E3_BOTTOM_SNAP",
            "label": "⚡反包",
            "title": "⚡低位反包逃逸",
            "score": score,
            "invalidation_price": inval,
            "reason_cn": (
                f"日线低位(偏MA20 {b20_prev:+.1f}%/买{td_buy})长下影反包拉起{rebound_pct:.1f}%"
                f"(收盘位{close_pos:.2f}), 尾盘站稳VW+3V+5V、OBV强"
            ),
        }

    return None


def simulate_vwap_wave_signals(
    merged: List[IntradayBar],
    vwaps: List[float],
    v3_curve: List[float],
    v5_curve: List[float],
    v20_curve: List[float],
    obvs: List[float],
    maobvs: List[float],
    *,
    daily: Optional[DailyContext] = None,
    pos: Optional[FollowPositionState] = None,
    code: str = "",
) -> Tuple[List[Dict[str, Any]], List[Tuple[int, float, int, float]], List[Dict[str, Any]], Dict[str, Any]]:
    """
    严格因果波段状态机 (FLAT -> LONG_T0 -> LONG_T1 -> REDUCED -> FLAT)：
    - FLAT 绝不发出 [阻]/[减1/2]/[清仓]；
    - LONG_T0 严格遵守 A 股 T+1，当日不发卖点；
    - 每波持仓最多触发 1 次 [阻]、1 次 [减1/2]、1 次 [清仓]；
    - 强势突破洗盘盾保护上升途中的健康洗盘，彻底消除 002645 12-25 假卖点。
    """
    n = len(merged)
    chart_signals: List[Dict[str, Any]] = []
    trend_arrows: List[Tuple[int, float, int, float]] = []
    escape_events: List[Dict[str, Any]] = []
    if n == 0:
        return chart_signals, trend_arrows, escape_events, {
            "count": 0, "win_count": 0, "win_rate_pct": 0.0,
            "avg_t1_high_pct": 0.0, "avg_wave_pnl_pct": 0.0,
        }

    pos_map = daily.daily_positioning_by_date if (daily and daily.daily_positioning_by_date) else {}
    hard_stop_pct = -5.0 if is_wide_limit_board(code or (pos.code if pos else "")) else -3.5

    # 找到真实持仓买入锚点索引（若存在）
    buy_real_idx = -1
    if pos and pos.buy_date and pos.cost_price > 0.0:
        for i, b in enumerate(merged):
            if b.date == pos.buy_date:
                buy_real_idx = i

    # 计算每天的成交量用于相对量比估计
    day_vols: Dict[str, float] = {}
    day_order: List[str] = []
    for b in merged:
        if b.date not in day_vols:
            day_vols[b.date] = 0.0
            day_order.append(b.date)
        day_vols[b.date] += max(0.0, b.volume)
    day_idx_map = {d: idx for idx, d in enumerate(day_order)}

    # 逐日估算平均 5 日量（严格因果，只用此前日期）
    est_avg_vol_by_day: Dict[str, float] = {}
    for di_i, d in enumerate(day_order):
        d_info = pos_map.get(d) or {}
        av_d = float(d_info.get("avg_vol_5d", 0.0) or 0.0)
        if av_d > 0.0:
            est_avg_vol_by_day[d] = av_d
        else:
            prev_vs = [day_vols[day_order[j]] for j in range(max(0, di_i - 5), di_i) if day_vols[day_order[j]] > 0]
            est_avg_vol_by_day[d] = (sum(prev_vs) / len(prev_vs)) if prev_vs else 0.0

    # 确定每日最后一个 bar 索引（用于日终收盘统计）
    day_end_idx: Dict[str, int] = {}
    for i, b in enumerate(merged):
        day_end_idx[b.date] = i

    state = "FLAT"              # FLAT | LONG_T0 | LONG_T1 | REDUCED
    entry_date = ""
    entry_day_idx = -99
    entry_price = 0.0
    # 关键修复：若真实持仓买入日早于当前图表视口首日（如 600150 2026-11-20 买入，20日图从 11-30 开始），
    # 初始即以 LONG_T1 载入，既纳入卖出管理又不会导致整段死锁在 FLAT 零信号！
    if (
        pos is not None
        and pos.current_shares > 0
        and pos.buy_date
        and pos.cost_price > 0.0
        and buy_real_idx == -1
        and pos.buy_date < merged[0].date
    ):
        state = "LONG_T1"
        entry_date = pos.buy_date
        entry_day_idx = -1
        entry_price = float(pos.cost_price)
    open_event: Optional[Dict[str, Any]] = None
    wave_emitted_reject = False
    wave_emitted_s1 = False
    cooldown_until_day_idx = -99

    scan_day = ""
    day_high = 0.0
    day_low = 0.0
    day_peak_idx = 0
    day_peak_px = 0.0
    day_cum_vol = 0.0
    day_start_idx = 0
    reject_state = "ABOVE"
    below_arm = 0
    above_rec = 0
    reb_peak = 0.0
    day_reject_cnt = 0
    below_vw_v3_run = 0
    below_vw_run = 0
    day_emitted_buy = False

    def _close_open_event(exit_date: str, exit_hhmm: str, exit_px: float, exit_reason: str) -> None:
        nonlocal open_event
        if open_event is not None and open_event.get("exit_date", "") == "":
            ep = float(open_event["entry_price"] or 0.0)
            pnl = ((exit_px / ep - 1.0) * 100.0) if ep > 0 else 0.0
            open_event["exit_date"] = exit_date
            open_event["exit_hhmm"] = exit_hhmm
            open_event["exit_price"] = round(exit_px, 3)
            open_event["wave_pnl_pct"] = round(pnl, 2)
            open_event["exit_reason"] = exit_reason
        open_event = None

    for i, b in enumerate(merged):
        d = b.date
        d_idx = day_idx_map.get(d, 0)
        if d != scan_day:
            # 跨日状态推进：LONG_T0 -> LONG_T1
            if state == "LONG_T0" and entry_date and d > entry_date:
                state = "LONG_T1"
            scan_day = d
            day_start_idx = i
            day_high = max(b.high, b.close)
            day_low = min(b.low, b.close) if b.low > 0 else b.close
            day_peak_idx = i
            day_peak_px = day_high
            day_cum_vol = 0.0
            reject_state = "ABOVE"
            below_arm = 0
            above_rec = 0
            reb_peak = 0.0
            day_reject_cnt = 0
            below_vw_v3_run = 0
            below_vw_run = 0
            day_emitted_buy = False
        else:
            if b.high >= day_peak_px:
                day_peak_px = b.high
                day_peak_idx = i
            day_high = max(day_high, b.high, b.close)
            if b.low > 0:
                day_low = min(day_low, b.low, b.close)
        day_cum_vol += max(0.0, b.volume)

        # 维护已打开逃逸事件的 T+1 / T+3 表现
        if open_event is not None and d > open_event["entry_date"]:
            held_d = d_idx - int(open_event["_entry_day_idx"])
            ep = float(open_event["entry_price"] or 0.0)
            if ep > 0:
                hi_p = (b.high / ep - 1.0) * 100.0
                cl_p = (b.close / ep - 1.0) * 100.0
                if held_d == 1:
                    open_event["t1_high_pct"] = round(max(open_event["t1_high_pct"], hi_p), 2)
                    open_event["t1_close_pct"] = round(cl_p, 2)
                if held_d <= 3:
                    open_event["t3_max_pct"] = round(max(open_event["t3_max_pct"], hi_p), 2)

        vw = vwaps[i]
        v3i = v3_curve[i]
        v5i = v5_curve[i]
        v20i = v20_curve[i]
        c = b.close
        if vw <= 0.0:
            continue

        # 真实持仓买入锚点：强制切入 LONG_T0
        if i == buy_real_idx and pos is not None:
            if open_event is not None:
                _close_open_event(d, b.hhmm, c, "切换至实盘持仓")
            chart_signals.append({
                "idx": i,
                "price": pos.cost_price,
                "kind": "BUY_REAL",
                "label": f"B {pos.cost_price:.2f}",
                "reason": f"持仓买入 {pos.buy_date} 成本 {pos.cost_price:.2f}",
            })
            state = "LONG_T0"
            entry_date = pos.buy_date
            entry_day_idx = d_idx
            entry_price = float(pos.cost_price)
            wave_emitted_reject = False
            wave_emitted_s1 = False
            continue

        # 15m 滚动 VWAP 斜率（因果）
        lb = max(day_start_idx, i - 10)
        vw_slope_pct = ((vw - vwaps[lb]) / vwaps[lb] * 100.0) if vwaps[lb] > 0 else 0.0
        d_info = pos_map.get(d)
        prev_close = float((d_info or {}).get("prev_close", 0.0) or 0.0)

        # ── FLAT：仅扫描钟摆逃逸买点，绝不输出任何卖点/受阻点 ──
        if state == "FLAT":
            if (
                not day_emitted_buy
                and d_idx >= cooldown_until_day_idx
                and (not pos or not pos.buy_date or d != pos.buy_date)
            ):
                # 计算相对量比（使用当日累计成交量 vs 前5日均量，尾盘接近 1:1）
                avg_v5 = est_avg_vol_by_day.get(d, 0.0)
                frac = max(0.15, (i - day_start_idx + 1) / max(1, day_end_idx.get(d, i) - day_start_idx + 1))
                vol_ratio = (day_cum_vol / frac / avg_v5) if avg_v5 > 0 else 1.0
                # 若是 5 日以上历史压缩的 48 bar/天数据，同样按 bar 序号比例估算
                esc = detect_pendulum_escape_bar(
                    price=c, day_high=day_high, day_low=day_low,
                    vw=vw, v3=v3i, v5=v5i, v20=v20i,
                    vw_slope_pct=vw_slope_pct,
                    obv=obvs[i], maobv=maobvs[i],
                    hhmm=b.hhmm, vol_ratio=vol_ratio,
                    d_info=d_info, allow_intraday_strong=True,
                )
                if esc is not None:
                    day_emitted_buy = True
                    chart_signals.append({
                        "idx": i,
                        "price": c,
                        "kind": "BUY_SIG",
                        "label": esc["label"],
                        "reason": f"{d} {b.hhmm} {esc['title']}({esc['score']}分): {esc['reason_cn']}",
                    })
                    state = "LONG_T0"
                    entry_date = d
                    entry_day_idx = d_idx
                    entry_price = c
                    wave_emitted_reject = False
                    wave_emitted_s1 = False
                    ev = {
                        "code": code or (pos.code if pos else ""),
                        "entry_date": d,
                        "entry_hhmm": b.hhmm,
                        "entry_price": round(c, 3),
                        "escape_type": esc["escape_type"],
                        "title": esc["title"],
                        "score": esc["score"],
                        "reason_cn": esc["reason_cn"],
                        "t1_high_pct": 0.0,
                        "t1_close_pct": 0.0,
                        "t3_max_pct": 0.0,
                        "exit_date": "",
                        "exit_hhmm": "",
                        "exit_price": 0.0,
                        "wave_pnl_pct": 0.0,
                        "exit_reason": "持有中",
                        "_entry_day_idx": d_idx,
                    }
                    escape_events.append(ev)
                    open_event = ev
            continue

        # ── LONG_T0：买入当日严格 T+1 锁定 ──
        if state == "LONG_T0":
            continue

        # ── LONG_T1 / REDUCED：强势突破洗盘盾 + 因果受阻减半 + 双线破位清仓 ──
        shield = is_strong_uptrend_pullback_shield(
            price=c, vw=vw, v3=v3i, prev_close=prev_close,
            vw_slope_pct=vw_slope_pct, obv=obvs[i], maobv=maobvs[i],
        )

        # 1. 硬止损兜底
        pnl_pct = ((c / entry_price - 1.0) * 100.0) if entry_price > 0 else 0.0
        if entry_price > 0 and pnl_pct <= hard_stop_pct:
            chart_signals.append({
                "idx": i, "price": c, "kind": "SELL_S2",
                "label": "清仓",
                "reason": f"{d} {b.hhmm} 浮亏{pnl_pct:+.2f}%触及硬止损{hard_stop_pct:.1f}%，机械清仓",
            })
            _close_open_event(d, b.hhmm, c, f"硬止损({pnl_pct:+.2f}%)")
            state = "FLAT"
            cooldown_until_day_idx = d_idx + 1
            continue

        # 2. 弱势反抽受阻（强势洗盘盾开启时绝对不误报！）
        if state == "LONG_T1" and not shield:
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
                weak_ctx = (vw_slope_pct <= 0.02) or (obvs[i] < maobvs[i])
                if weak_ctx and c < reb_peak * 0.9970 and c < vw * 0.9985:
                    day_reject_cnt += 1
                    reject_state = "BELOW_ARMED"
                    if day_reject_cnt == 1 and not wave_emitted_reject:
                        wave_emitted_reject = True
                        chart_signals.append({
                            "idx": i, "price": reb_peak, "kind": "REJECT",
                            "label": "阻",
                            "reason": f"{d} {b.hhmm} 反抽VWAP({vw:.2f})受阻回落",
                        })
                    elif day_reject_cnt >= 2 and not wave_emitted_s1:
                        wave_emitted_s1 = True
                        chart_signals.append({
                            "idx": i, "price": c, "kind": "SELL_S1",
                            "label": "减1/2",
                            "reason": f"{d} {b.hhmm} 反抽VWAP受阻第{day_reject_cnt}次，建议减半",
                        })
                        state = "REDUCED"
                        continue

        # 3. 破 VW+3V + OBV 走弱清仓（或已减仓继续压在 VW 下）
        if c < vw * 0.9985:
            below_vw_run += 1
        else:
            below_vw_run = 0

        if not shield and c < vw * 0.9985 and v3i > 0.0 and c < v3i * 0.9985:
            below_vw_v3_run += 1
        else:
            below_vw_v3_run = 0

        should_exit_break = (below_vw_v3_run >= 4 and obvs[i] < maobvs[i])
        should_exit_reduced = (state == "REDUCED" and not shield and below_vw_run >= 6 and obvs[i] < maobvs[i])
        if should_exit_break or should_exit_reduced:
            reason_txt = (
                f"{d} {b.hhmm} 破VW({vw:.2f})+3V({v3i:.2f})且OBV弱，机械清仓"
                if should_exit_break
                else f"{d} {b.hhmm} 减仓后续弱压VW({vw:.2f})下，清仓"
            )
            chart_signals.append({
                "idx": i, "price": c, "kind": "SELL_S2",
                "label": "清仓",
                "reason": reason_txt,
            })
            if day_peak_idx < i and day_peak_px > c * 1.008:
                trend_arrows.append((day_peak_idx, day_peak_px, i, c))
            _close_open_event(d, b.hhmm, c, "破VW+3V清仓" if should_exit_break else "减后续弱清仓")
            state = "FLAT"
            cooldown_until_day_idx = d_idx + 1

    # 仍在持有中的逃逸事件按最新收盘价结算浮动盈亏
    last_c = merged[-1].close
    for ev in escape_events:
        if not ev.get("exit_date"):
            ep = float(ev["entry_price"] or 0.0)
            ev["wave_pnl_pct"] = round(((last_c / ep - 1.0) * 100.0) if ep > 0 else 0.0, 2)
        ev.pop("_entry_day_idx", None)

    cnt = len(escape_events)
    wins = sum(1 for e in escape_events if float(e.get("wave_pnl_pct", 0.0)) > 0 or float(e.get("t1_high_pct", 0.0)) >= 1.5)
    avg_t1 = (sum(float(e.get("t1_high_pct", 0.0)) for e in escape_events) / cnt) if cnt else 0.0
    avg_pnl = (sum(float(e.get("wave_pnl_pct", 0.0)) for e in escape_events) / cnt) if cnt else 0.0
    summary = {
        "count": cnt,
        "win_count": wins,
        "win_rate_pct": round(wins / cnt * 100.0, 1) if cnt else 0.0,
        "avg_t1_high_pct": round(avg_t1, 2),
        "avg_wave_pnl_pct": round(avg_pnl, 2),
    }
    return chart_signals, trend_arrows, escape_events, summary
