"""量价结构观察证据；不推断资金身份，不产生交易指令。"""
from __future__ import annotations

import math
from typing import Any, Dict


def _number(value: Any) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _is_two_decimal(value: float) -> bool:
    return value > 0.0 and abs(value * 100.0 - round(value * 100.0)) <= 1e-4


def build_structure_strength(quote: Dict[str, Any], daily: Dict[str, Any],
                             verified_10v: float) -> Dict[str, Any]:
    """只使用截至昨日结构与当前报价；调用方负责交易日、freshness 与10V质量校验。"""
    px = _number(quote.get("price") or quote.get("trade") or quote.get("close"))
    vw = _number(quote.get("vwap"))
    volume = _number(quote.get("volume") or quote.get("vol"))
    ratio = _number(quote.get("ratio") or quote.get("vol_ratio"))
    open_px = _number(quote.get("open"))
    low_px = _number(quote.get("low"))
    high_today = _number(quote.get("high"))
    v3, v5, v10 = (_number(daily.get(k)) for k in ("vwap3", "vwap5", "vwap10"))
    previous = _number(daily.get("close_pre1"))
    high = max(_number(daily.get("hi_pre1")), _number(daily.get("hi_10d")))
    hold_days = _number(daily.get("vwap10_hold_days"))
    aligned = v3 >= v5 >= v10 > 0
    above_cost = verified_10v > 0 and px >= verified_10v * .995
    supported = vw > 0 and px >= vw and volume > 0
    breakout = above_cost and high > 0 and previous > 0 and px >= high * 1.002
    trend_hold = (above_cost and aligned and hold_days >= 3
                  and previous >= v10 and px >= v5 * .995)
    trend_retest = (above_cost and aligned and hold_days >= 3
                    and previous >= v10 and not trend_hold)
    reclaim = (above_cost and v10 > 0 and 0 < previous < v10
               and px >= v10 and high > 0 and px >= _number(daily.get("hi_pre1")) > 0)
    stage = ("BREAKOUT" if breakout else "TREND_HOLD" if trend_hold else
             "TREND_RETEST" if trend_retest else "RECLAIM" if reclaim else "NONE")
    # 缩量整理允许承接观察；突破和收复仍要求有效放量，拒绝用缺失量比伪造承接。
    volume_supported = ratio >= (.4 if stage in ("TREND_HOLD", "TREND_RETEST") else .8)
    # 回测层只解释既有趋势的整理状态；多日对照未证明可作为独立新增入榜依据。
    qualified = stage not in ("NONE", "TREND_RETEST") and supported and volume_supported
    pullback = max(0.0, (high_today - px) / high_today * 100) if high_today > 0 else None
    vwap_bias = (px / vw - 1) * 100 if vw > 0 else None
    # 高于分时 VWAP 的过度延伸与新增结构的走坏率相关，降权但不改变资格。
    extension_penalty = min(20.0, max(0.0, ((vwap_bias or 0.0) - 0.5) * 10.0))
    # 结构完整度、突破、承接、过度延伸和回落决定排序；不按当日涨幅排名。
    cost_lift = max(0.0, (v3 / v10 - 1) * 100) if v10 > 0 and v3 > 0 else 0.0
    historical_strength = max(0.0, _number(daily.get("ret20d")))
    score = (35.0 * above_cost + 15.0 * aligned + min(10.0, hold_days * 2)
             + (35.0 if breakout else 15.0 if trend_hold else 8.0 if trend_retest else 10.0 if reclaim else 0.0)
             + min(20.0, cost_lift) + min(10.0, historical_strength / 5)
             + 10.0 * supported + min(5.0, ratio * 2)
             - min(20.0, (pullback or 0.0) * 3))
    reason = ("unverified_10v" if verified_10v <= 0 else "no_price_structure" if stage == "NONE"
              else "missing_volume" if volume <= 0 else "below_intraday_vwap" if not supported
              else "insufficient_volume_ratio" if not volume_supported
              else "retest_observation_only" if stage == "TREND_RETEST" else "qualified")

    # 开盘即最低 (Open≈Low, 分位差 0~1 分) + 单日真实 VWAP 主升观察证据
    has_valid_ohlc = (
        open_px > 0.0 and low_px > 0.0 and high_today > 0.0
        and low_px <= open_px <= high_today
    )
    has_two_decimal = _is_two_decimal(open_px) and _is_two_decimal(low_px)
    explicit_proxy = quote.get("open_low_proxy") is True
    explicit_verified = quote.get("open_low_verified")
    if explicit_proxy:
        open_low_proxy = bool(has_valid_ohlc)
        open_low_verified = False
    elif explicit_verified is False:
        open_low_proxy = False
        open_low_verified = False
    elif explicit_verified is True:
        open_low_proxy = False
        open_low_verified = bool(has_valid_ohlc and has_two_decimal)
    else:
        open_low_proxy = False
        open_low_verified = bool(
            quote.get("open") is not None
            and quote.get("low") is not None
            and has_valid_ohlc
            and has_two_decimal
        )

    open_cents = int(round(open_px * 100.0)) if open_px > 0.0 else 0
    low_cents = int(round(low_px * 100.0)) if low_px > 0.0 else 0
    diff_cents = open_cents - low_cents
    open_approx_low = bool(
        (open_low_verified or open_low_proxy)
        and high_today > low_px
        and px > open_px
        and 0 <= diff_cents <= 1
    )
    vwap_source = quote.get("vwap_source")
    real_vwap_supported = bool(vwap_source not in ("unavailable", "fallback") and supported)
    max_pullback_pct = _number(quote.get("open_low_max_pullback_pct")) or 2.0
    open_low_vwap_frame = bool(
        open_approx_low
        and real_vwap_supported
        and volume_supported
        and (int(round(px * 100.0)) - open_cents >= 2)
        and pullback is not None
        and pullback <= max_pullback_pct
    )
    evidence_quality = (
        "verified" if open_low_verified
        else "minute_proxy" if open_low_proxy
        else "unverified"
    )

    return dict(stage=stage, score=round(max(0.0, score), 2), qualified=qualified,
                reason=reason, cost_aligned=aligned, hold_days=hold_days,
                daily_turnover=daily.get("daily_turnover_evidence") or {},
                cost_lift_pct=round(cost_lift, 2), historical_strength_pct=historical_strength,
                vwap_bias_pct=round(vwap_bias, 3) if vwap_bias is not None else None,
                vwap_extension_penalty=round(extension_penalty, 2),
                breakout_level=high or None, ref_10v=verified_10v or None,
                vwap_supported=supported, volume_ratio=ratio or None,
                pullback_pct=round(pullback, 2) if pullback is not None else None,
                open_approx_low=open_approx_low,
                open_low_diff_cents=diff_cents if open_approx_low else None,
                real_vwap_supported=real_vwap_supported,
                open_low_vwap_frame=open_low_vwap_frame,
                open_low_verified=open_low_verified,
                open_low_proxy=open_low_proxy,
                evidence_quality=evidence_quality)
