# -*- coding: utf-8 -*-
"""
ats/signal_convergence_hub.py — 全局信号收敛中枢与质量递进状态机（TK/ATS 共享单例）

核心设计原则：
1. 零 UI 依赖、全内存 O(1)、threading.RLock 线程安全，绝不在评估路径执行阻塞 SQLite/磁盘 refresh。
2. 异动先入内部状态池 (StockMonitorState)，经五维质量评估 (0~100) + 市场生态门禁 + 持续性/质量递进门禁
   (Progression Gate) 筛选后，仅放行真正有价值且具备增量证据的信号。
3. 重复播报不再“到点就重播”，必须具备真实价格台阶推进、量能持续放大、多源共振升级或形态演进之一，
   且受封板锁定与单日次数上限 (买点最多 3 次) 约束。
4. 板块/群体退潮经 MacroEbbAggregator 同窗合并为 1 条摘要并全局节流 (>=180s, 单板块同日<=2次, 全局软上限<=12条)。
5. 全局播报节拍为质量优先软预算 (全天非 P0 默认 60 条, 60s<=3, 600s<=14)；P0 持仓风控与顶级 G4/红榜高共振
   (quality>=90 且强递进/首报) 不被软预算误杀。
6. 路径统一经 sys_utils.get_app_root() / sys_utils.get_conf_path() 解析（禁止裸路径向上推导）。
"""

from __future__ import annotations

import collections
import json
import logging
import math
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger("ats.signal_convergence_hub")


# ---------------------------------------------------------------------------
# 路径与基础工具
# ---------------------------------------------------------------------------
def _resolve_app_root(root_dir: Optional[str | Path] = None) -> Path:
    if root_dir:
        return Path(root_dir)
    try:
        from sys_utils import get_app_root
        return Path(get_app_root())
    except Exception:
        return Path(os.path.dirname(os.path.abspath(sys.executable)))


def _resolve_conf_path(filename: str) -> Path:
    try:
        from sys_utils import get_conf_path
        return Path(get_conf_path(filename))
    except Exception:
        return _resolve_app_root() / "config" / filename


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else default
    except (TypeError, ValueError):
        return default


def _norm_code6(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if "." in s:
        s = s.split(".", 1)[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return s[:6]
    return digits.zfill(6)[-6:]


def _is_wide_limit_board(code: str) -> bool:
    c = _norm_code6(code)
    return c.startswith(("300", "301", "688", "689", "920"))


def _limit_pct_for_code(code: str) -> float:
    c = _norm_code6(code)
    if c.startswith(("300", "301", "688", "689")):
        return 20.0
    if c.startswith(("43", "83", "87", "92")):
        return 30.0
    return 10.0


def _is_sealed_limit_pct(code: str, day_pct: float) -> bool:
    c = _norm_code6(code)
    if c.startswith(("300", "301", "688", "689")):
        return float(day_pct) >= 19.6
    if c.startswith(("43", "83", "87", "92")):
        return float(day_pct) >= 29.6
    return float(day_pct) >= 9.6


def _day_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _hhmmss_int(ts: float) -> int:
    lt = time.localtime(ts)
    return lt.tm_hour * 10000 + lt.tm_min * 100 + lt.tm_sec


# ---------------------------------------------------------------------------
# 实证红/黑榜先验路线表（与 UnifiedSignalLedger 近 13 日 52,389 条结算对齐）
# ---------------------------------------------------------------------------
_REDLIST_ROUTES: frozenset[str] = frozenset({
    "open_is_low",
    "strong_auction_open",
    "OPEN_LOW_VWAP_CONFIRMED",
    "TAIL_LURKING",
    "funnel:tail_lurking",
    "low_open_breakout",
    "BREAKOUT_STAR",
    "AUCTION_SNIPER",
    "funnel:auction_sniper",
    "MINED_MA5_BREAKOUT_BUY",
    "MINED_MA5_SUPER_TREND",
    "HOLD_SUPPORT_CONFIRMED",
    "RECLAIM_CONFIRMED",
    "FIRST_CATCH",
    "GRADIENT_UPGRADE",
    "MULTIDAY_CONTINUE",
    "PROMOTED_TO_CORE_LEADER",
    "hot_pool:PROMOTED_TO_CORE_LEADER",
    "hot_pool:OPEN_LOW_VWAP_CONFIRMED",
    "hot_pool:FIRST_OBSERVED_BOTTOM",
    "V3_K1_HEAD_UP",
    "V3_K2_CHARGE",
    "V3_K4_IMPULSE",
    "潮汐钟摆V3:V3_K1_HEAD_UP",
    "潮汐钟摆V3:V3_K2_CHARGE",
    "潮汐钟摆V3:V3_K4_IMPULSE",
    "EXHAUSTION_LAUNCH",
    "EXHAUSTION_3V_BREAK",
    "潮汐超跌反攻:EXHAUSTION_LAUNCH",
    "潮汐超跌反攻:EXHAUSTION_3V_BREAK",
    "TDX自选监控:EXHAUSTION_LAUNCH",
    "TDX自选监控:EXHAUSTION_3V_BREAK",
    "MAIN_UPTREND_BASE_BREAK",
    "MAIN_UPTREND_PULLBACK",
    "MAIN_UPTREND_CHANNEL",
    "潮汐主升结构:MAIN_UPTREND_BASE_BREAK",
    "潮汐主升结构:MAIN_UPTREND_PULLBACK",
    "潮汐主升结构:MAIN_UPTREND_CHANNEL",
    "V3_SHADOW_SHADOW_ENTRY",
    "LEADER_ATTACK",
    "LADDER_HIGH",
    "INTRADAY_STRONG_BREAKOUT",
})

_HIGH_CONVICTION_PREFIXES: tuple[str, ...] = (
    "exit_guard:",
)

_NEGATIVE_EXPECTATION_ROUTES: frozenset[str] = frozenset({
    "live_strategy:ALERT",
    "live_strategy:MOMENTUM",
    "hot_pool:REARMED",
    "hot_pool:FIRST_OBSERVED_BOTTOM",
    "hot_pool:EVICTED",
    "v3:tide_launch",
    "ALERT",
    "MOMENTUM",
    "REARMED",
    "gap_up",
    "pullback_upper",
    "live_strategy:gap_up",
    "live_strategy:pullback_upper",
    "HOT_RANK_ROTATION",
})

_HARD_VETO_KEYWORDS: tuple[str, ...] = (
    "均线空头排列下行",
    "均线空头",
    "水下诱多",
    "退潮期非龙头",
    "低开破位杀跌",
    "低开破位",
    "严重水下",
    "禁止接飞刀",
    "禁止赌博",
)

_STAGE_UPGRADE_KEYWORDS: tuple[str, ...] = (
    "炸板回封",
    "回封",
    "晋级核心领涨",
    "主升领涨",
    "空间高度龙",
    "空间总龙",
)

_P0_PROTECT_KEYWORDS: tuple[str, ...] = (
    "破位止损",
    "买错立斩",
    "高潮平仓",
    "过热未加速",
    "集中买入指令",
    "集中平仓警报",
    "集中调仓",
    "硬止损",
    "移动追踪止盈",
    "保本保护",
    "次日不及预期",
    "坚决止损",
    "反抽减仓",
    "遇阻警示",
    "严禁追高",
)

_TK_NON_HOLDING_NOISE_KEYWORDS: tuple[str, ...] = (
    "[日线] 极度缩量",
    "[日线]: 极度缩量",
    "[日线] 支撑位企稳",
    "[日线]: 支撑位企稳",
    "[Risk] 持有",
    "持有 仓位",
    "[T+1限制]",
)

_STATE_SORT_PRIORITY: Dict[str, int] = {
    "RISK_ACTIVE": 0,
    "PROGRESSED": 1,
    "QUALIFIED": 2,
    "CANDIDATE": 3,
    "SATURATED": 4,
    "EXPIRED": 5,
}

_STATE_CN: Dict[str, str] = {
    "CANDIDATE": "观察中",
    "QUALIFIED": "已放行",
    "PROGRESSED": "递进续报",
    "SATURATED": "已饱和静默",
    "RISK_ACTIVE": "退潮/风控",
    "EXPIRED": "已过期",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "daily_soft_budget": 300,
    "reserved_high_score_min": 75.0,
    "reserved_daily_cap": 100,
    "window_60s_max": 12,
    "window_600s_max": 60,
    "macro_ebb_cooldown_sec": 90.0,
    "macro_ebb_daily_cap": 24,
    "sector_ebb_daily_cap": 2,
    "buy_daily_cap": 3,
    "buy_progression_interval_sec": 900.0,
    "buy_upgrade_interval_sec": 600.0,
    "risk_holding_interval_sec": 300.0,
    "risk_non_holding_interval_sec": 900.0,
    "risk_daily_cap": 2,
    "tk_defer_buy_voice_to_ats": False,
    "candidate_expire_sec": 1800.0,
    "threshold_green": 54.0,
    "threshold_yellow": 58.0,
    "threshold_red": 65.0,
    "red_chase_penalty": 8.0,
    "red_defensive_penalty": 0.0,
    "st_non_holding_penalty": 15.0,
    "auto_adapt_enabled": False,
    "adapt_target_per_10m_min": 2,
    "adapt_target_per_10m_max": 12,
    "adapt_min_interval_sec": 300.0,
}

CONVERGENCE_PRESETS: Dict[str, Dict[str, Any]] = {
    "宽松": {
        "threshold_green": 48.0,
        "threshold_yellow": 52.0,
        "threshold_red": 58.0,
        "red_chase_penalty": 4.0,
        "red_defensive_penalty": 0.0,
        "st_non_holding_penalty": 10.0,
        "daily_soft_budget": 500,
        "window_60s_max": 20,
        "window_600s_max": 100,
        "buy_daily_cap": 4,
        "buy_progression_interval_sec": 600.0,
    },
    "标准": {
        "threshold_green": 54.0,
        "threshold_yellow": 58.0,
        "threshold_red": 65.0,
        "red_chase_penalty": 8.0,
        "red_defensive_penalty": 0.0,
        "st_non_holding_penalty": 15.0,
        "daily_soft_budget": 300,
        "window_60s_max": 12,
        "window_600s_max": 60,
        "buy_daily_cap": 3,
        "buy_progression_interval_sec": 900.0,
    },
    "严格": {
        "threshold_green": 60.0,
        "threshold_yellow": 64.0,
        "threshold_red": 72.0,
        "red_chase_penalty": 14.0,
        "red_defensive_penalty": 4.0,
        "st_non_holding_penalty": 20.0,
        "daily_soft_budget": 150,
        "window_60s_max": 6,
        "window_600s_max": 30,
        "buy_daily_cap": 2,
        "buy_progression_interval_sec": 1200.0,
    },
}

SUPPRESSION_CODE_CN: Dict[str, str] = {
    "HOLD_IN_POOL": "质量不足",
    "SUPPRESS_REGIME": "红灯门槛",
    "SUPPRESS_LOW_QUALITY": "低分/观望",
    "SUPPRESS_SEALED": "封死涨停",
    "SUPPRESS_NO_PROGRESSION": "冷却/无递进",
    "SUPPRESS_CAP": "达日上限",
    "SUPPRESS_BUDGET": "节拍预算",
    "SUPPRESS_PREOPEN": "竞价撤单",
    "SUPPRESS_NON_HOLDING_NOISE": "非持仓噪音",
    "SUPPRESS_MACRO_COOLDOWN": "退潮冷却",
    "SUPPRESS_MACRO_CAP": "退潮上限",
    "SUPPRESS_DEFER_ATS": "交ATS播报",
}

_INT_CONFIG_BOUNDS: Dict[str, Tuple[int, int]] = {
    "daily_soft_budget": (10, 5000),
    "reserved_daily_cap": (0, 1000),
    "window_60s_max": (1, 120),
    "window_600s_max": (1, 600),
    "macro_ebb_daily_cap": (1, 200),
    "sector_ebb_daily_cap": (1, 20),
    "buy_daily_cap": (1, 20),
    "risk_daily_cap": (1, 20),
    "adapt_target_per_10m_min": (0, 100),
    "adapt_target_per_10m_max": (1, 200),
}

_FLOAT_CONFIG_BOUNDS: Dict[str, Tuple[float, float]] = {
    "threshold_green": (30.0, 95.0),
    "threshold_yellow": (30.0, 95.0),
    "threshold_red": (30.0, 95.0),
    "reserved_high_score_min": (55.0, 95.0),
    "red_chase_penalty": (0.0, 40.0),
    "red_defensive_penalty": (0.0, 40.0),
    "st_non_holding_penalty": (0.0, 40.0),
    "macro_ebb_cooldown_sec": (0.0, 7200.0),
    "buy_progression_interval_sec": (0.0, 7200.0),
    "buy_upgrade_interval_sec": (0.0, 7200.0),
    "risk_holding_interval_sec": (0.0, 7200.0),
    "risk_non_holding_interval_sec": (0.0, 7200.0),
    "candidate_expire_sec": (60.0, 14400.0),
    "adapt_min_interval_sec": (30.0, 3600.0),
}

_BOOL_CONFIG_KEYS: Set[str] = {
    "tk_defer_buy_voice_to_ats",
    "auto_adapt_enabled",
}

_EMIT_KIND_CN: Dict[str, str] = {
    "EMIT_FIRST": "首报",
    "EMIT_PROGRESSION": "递进",
    "EMIT_RISK": "风控",
    "MACRO_EBB": "退潮",
    "SECTOR_EBB": "退潮",
    "GROUP_EBB_WARN": "群退",
    "MACRO_EBB_SUMMARY": "批退",
}

_CORE_PRIORITY_SOURCES: frozenset[str] = frozenset({
    "龙头突击",
    "梯度热榜",
    "潮汐主升结构",
    "潮汐钟摆V3",
    "潮汐超跌反攻",
    "潮汐生态接替",
    "潮汐板块轮转",
})


def _sanitize_config_updates(updates: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """忽略未知键并对收敛中枢配置做类型归一化与安全上下界钳制。"""
    clean: Dict[str, Any] = {}
    if not isinstance(updates, dict):
        return clean
    for k, v in updates.items():
        if k not in DEFAULT_CONFIG:
            continue
        if k in _BOOL_CONFIG_KEYS:
            clean[k] = bool(v)
        elif k in _INT_CONFIG_BOUNDS:
            lo, hi = _INT_CONFIG_BOUNDS[k]
            iv = int(round(_safe_float(v, float(DEFAULT_CONFIG[k]))))
            clean[k] = max(lo, min(hi, iv))
        elif k in _FLOAT_CONFIG_BOUNDS:
            lo, hi = _FLOAT_CONFIG_BOUNDS[k]
            fv = _safe_float(v, float(DEFAULT_CONFIG[k]))
            clean[k] = round(max(lo, min(hi, fv)), 2)
    return clean


def _regime_threshold_key(regime_light: str) -> str:
    light = str(regime_light or "YELLOW_SELECTIVE").upper()
    if light == "GREEN_OFFENSE":
        return "threshold_green"
    if light == "RED_DEFENSE":
        return "threshold_red"
    return "threshold_yellow"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class SignalCandidate:
    code: str
    name: str
    source: str
    direction: str  # "BUY" | "RISK" | "MACRO_EBB" | "MACRO_ROTATE"
    signal_kind: str
    reason: str
    raw_score: float = 0.0
    price: float = 0.0
    day_pct: float = 0.0
    vwap: float = 0.0
    vwap_bias_pct: float = 0.0
    vol_ratio: float = 0.0
    amount_yuan: float = 0.0
    open_price: float = 0.0
    low_price: float = 0.0
    is_sealed_limit: bool = False
    is_open_low: bool = False
    gradient: int = 0
    resonance_sources: Tuple[str, ...] = ()
    sector: str = ""
    sector_strength: float = 0.0
    is_holding: bool = False
    is_favorite: bool = False
    route_id: str = ""
    ts: float = 0.0
    is_force: bool = False
    owner: str = "ats"
    risk_level: int = 0  # 0/1/2 (1=预警, 2=破位/硬止损)
    observe_followup: str = ""  # OBSERVE_ESCALATED / OBSERVE_EXPIRED


@dataclass
class ConvergenceDecision:
    admit: bool
    decision_code: str
    quality_score: float
    state: str
    progression_tag: str = ""
    merged_reason: str = ""
    merged_name: str = ""
    priority_hint: int = 3
    breakdown: Dict[str, float] = field(default_factory=dict)


@dataclass
class StockMonitorState:
    code: str
    name: str = ""
    state: str = "CANDIDATE"
    first_seen_ts: float = 0.0
    last_seen_ts: float = 0.0
    first_seen_price: float = 0.0
    hit_count: int = 0
    distinct_sources: Set[str] = field(default_factory=set)
    distinct_kinds: Set[str] = field(default_factory=set)
    latest_price: float = 0.0
    latest_pct: float = 0.0
    latest_vwap_bias: float = 0.0
    latest_vol_ratio: float = 0.0
    latest_amount_yuan: float = 0.0
    latest_gradient: int = 0
    latest_sector: str = ""
    peak_quality: float = 0.0
    latest_quality: float = 0.0
    quality_breakdown: Dict[str, float] = field(default_factory=dict)
    buy_broadcast_count: int = 0
    last_buy_ts: float = 0.0
    last_buy_price: float = 0.0
    last_buy_pct: float = 0.0
    last_buy_vol_ratio: float = 0.0
    last_buy_amount_yuan: float = 0.0
    last_buy_gradient: int = 0
    last_buy_sources: Set[str] = field(default_factory=set)
    last_buy_sealed: bool = False
    last_buy_reason: str = ""
    risk_broadcast_count: int = 0
    last_risk_ts: float = 0.0
    last_risk_level: int = 0
    last_risk_price: float = 0.0
    last_risk_pct: float = 0.0
    last_decision: str = ""
    last_reason: str = ""
    last_progression_tag: str = ""


# ---------------------------------------------------------------------------
# 纯函数：五维质量评估
# ---------------------------------------------------------------------------
def _route_keys_for_candidate(cand: SignalCandidate) -> Tuple[str, ...]:
    keys: List[str] = []
    if cand.route_id:
        keys.append(cand.route_id)
        if ":" in cand.route_id:
            keys.append(cand.route_id.split(":", 1)[1])
    if cand.signal_kind:
        keys.append(cand.signal_kind)
    return tuple(keys)


def _is_redlist_candidate(cand: SignalCandidate) -> bool:
    for rk in _route_keys_for_candidate(cand):
        if rk in _REDLIST_ROUTES or any(rk.startswith(p) for p in _HIGH_CONVICTION_PREFIXES):
            return True
    reason_s = str(cand.reason or "")
    if any(kw in reason_s for kw in (
        "开盘即最低", "光脚均线主升", "竞价狙击", "尾盘潜伏", "多维共振升级", "第一时间挖掘",
        "晋级核心领涨", "潮汐影子确认", "钟摆引领冲关", "钟摆突发异动",
        "赛马突然冒头", "主动扫买", "双加速", "起跳新星", "突破加仓", "跟单",
        "核心主升", "低开走高", "金针探底", "大阳涨", "反弹确认", "底部潜伏观察", "筑底基座",
        "超跌反攻", "放量破3V", "反身低吸", "脱离成本狙击", "先锋突破",
        "底转主升", "主升回踩", "通道主升", "日线主升",
        "钟摆引领冲关", "钟摆率先冒头", "钟摆突发异动",
    )):
        return True
    return False


def _is_low_auction_watch(cand: SignalCandidate) -> bool:
    rsn = str(cand.reason or "")
    if "竞价观望" in rsn:
        return True
    if cand.raw_score > 0 and cand.raw_score < 70.0 and not cand.is_holding and not _is_redlist_candidate(cand):
        return True
    return False


def evaluate_signal_quality(
    state: Optional[StockMonitorState],
    cand: SignalCandidate,
    regime_snap: Optional[Dict[str, Any]] = None,
    scorecard_map: Optional[Dict[str, Dict[str, Any]]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[float, Dict[str, float]]:
    """五维信号质量评估 (0~100 分)，纯函数可独立单测。"""
    cfg = config if isinstance(config, dict) else DEFAULT_CONFIG
    sources = set(state.distinct_sources) if state is not None else set()
    if cand.source:
        sources.add(cand.source)
    for s in (cand.resonance_sources or ()):
        if s:
            sources.add(str(s))
    n_src = len(sources)
    is_redlist = _is_redlist_candidate(cand)
    is_low_watch = _is_low_auction_watch(cand)
    reason_s = str(cand.reason or "")

    # ① 多源共振分 (0~28)
    if cand.gradient >= 4 or n_src >= 3:
        d_resonance = 28.0 if (cand.gradient >= 4 and n_src >= 2) else 26.0
    elif cand.gradient == 3 or n_src == 2:
        d_resonance = 24.0 if cand.gradient == 3 else 22.0
    elif is_redlist:
        d_resonance = 20.0
    elif cand.raw_score >= 90.0 and not is_low_watch:
        d_resonance = 16.0
    else:
        d_resonance = 8.0

    # 若显式带淘汰梯度 (G0) 且非持仓买点，或命中硬否决词
    has_veto = any(kw in reason_s for kw in _HARD_VETO_KEYWORDS)
    if has_veto and not cand.is_holding:
        d_resonance -= 20.0
    elif (
        cand.source in ("潮汐捕手", "多日捕手")
        and "潮汐影子确认" not in reason_s
        and (
            "G0" in reason_s
            or "走弱淘汰" in reason_s
            or (state is not None and state.latest_gradient == 0 and cand.gradient == 0 and state.hit_count >= 2)
        )
    ):
        d_resonance -= 10.0

    # ② 实证路由胜率分 (0~22)
    d_route = 12.0
    sc_entry = None
    if scorecard_map:
        for rk in _route_keys_for_candidate(cand):
            if rk in scorecard_map:
                sc_entry = scorecard_map[rk]
                break
    open_low_hit = bool(cand.is_open_low or "开盘即最低" in reason_s or "Open≈Low" in reason_s or "Open=Low" in reason_s or "光脚加速" in reason_s)
    if sc_entry is not None and int(sc_entry.get("sample_count") or 0) >= 15:
        pf = _safe_float(sc_entry.get("profit_factor"), 1.0)
        t1c = _safe_float(sc_entry.get("avg_t1_close_pct"), 0.0)
        wr = _safe_float(sc_entry.get("win_rate"), 0.5)
        if pf >= 1.3 and t1c > 0.0:
            d_route = 21.0 if pf >= 1.5 else 19.0
        elif pf >= 1.1 and t1c >= -0.2:
            d_route = 16.0
        elif t1c <= -0.5 or wr < 0.38:
            d_route = 6.0
        else:
            d_route = 11.0
    else:
        rks = _route_keys_for_candidate(cand)
        if is_redlist:
            d_route = 20.0
        elif any(rk in _NEGATIVE_EXPECTATION_ROUTES for rk in rks):
            d_route = 6.0
        elif cand.raw_score >= 92.0 and not is_low_watch:
            d_route = 17.0
        elif cand.raw_score >= 85.0 and not is_low_watch:
            d_route = 15.0
        elif cand.raw_score >= 78.0 and not is_low_watch:
            d_route = 12.0
        else:
            d_route = 7.0
    sealed_now = bool(cand.is_sealed_limit or (cand.day_pct > 0 and _is_sealed_limit_pct(cand.code, cand.day_pct)))
    limit_pct = _limit_pct_for_code(cand.code)
    if is_redlist and (open_low_hit or cand.vol_ratio >= 1.8 or cand.gradient >= 3):
        d_route = max(d_route, 19.0)
    if cand.signal_kind == "HOT_RANK_ROTATION" and cand.gradient >= 3 and not sealed_now:
        d_route = max(d_route, 17.0)

    # ③ 量价结构与可买空间分 (0~26)
    d_structure = 0.0
    if open_low_hit:
        d_structure += 8.0

    vb = _safe_float(cand.vwap_bias_pct, 0.0)
    has_vwap = (cand.vwap > 0.0) or (vb != 0.0)
    if has_vwap:
        if -0.3 <= vb <= 3.5:
            d_structure += 8.0
        elif 3.5 < vb <= 4.5:
            d_structure += 3.0
        elif vb > 4.5 and cand.day_pct > (limit_pct * 0.7):
            d_structure -= 12.0
        elif vb < -1.5:
            d_structure -= 8.0
    else:
        # 缺少显式 VWAP 时，仅当文案带有站稳/承接等结构词时给部分分，避免盲给满分
        d_structure += 6.0 if any(k in reason_s for k in ("站稳", "承接", "企稳", "突破", "主升", "领涨", "观察带", "起势", "冲关", "冒头")) else 3.0

    if cand.vol_ratio >= 1.8 or cand.amount_yuan >= 1.5e8:
        d_structure += 6.0
    elif cand.vol_ratio >= 1.2 or cand.amount_yuan >= 0.8e8:
        d_structure += 4.0
    elif (cand.vol_ratio >= 0.8 or cand.amount_yuan >= 0.3e8 or (cand.vol_ratio == 0.0 and cand.amount_yuan == 0.0)) and (is_redlist or cand.gradient >= 3):
        d_structure += 3.0

    if sealed_now:
        is_re_seal = any(k in reason_s for k in ("炸板回封", "回封", "首封"))
        d_structure += 2.0 if is_re_seal else -16.0
    elif cand.day_pct == 0.0 or (limit_pct - cand.day_pct) >= 2.0:
        d_structure += 4.0

    if is_low_watch:
        d_structure -= 22.0

    # ④ 市场生态与诱多门禁分 (-40 ~ +6)
    regime_light = str((regime_snap or {}).get("regime_light") or "YELLOW_SELECTIVE").upper()
    red_chase_pen = abs(_safe_float(cfg.get("red_chase_penalty", 8.0), 8.0))
    red_def_pen = abs(_safe_float(cfg.get("red_defensive_penalty", 0.0), 0.0))
    st_pen = abs(_safe_float(cfg.get("st_non_holding_penalty", 15.0), 15.0))
    if cand.direction == "RISK" and cand.is_holding:
        d_regime = 0.0
    elif regime_light == "GREEN_OFFENSE":
        d_regime = 6.0
    elif regime_light == "RED_DEFENSE":
        is_defensive_buy = any(
            k in reason_s for k in (
                "尾盘潜伏", "低吸", "承接", "Open≈Low", "超跌反攻", "放量破3V",
                "反身低吸", "光脚加速", "脱离成本狙击", "引领冲关", "率先冒头",
                "底转主升", "主升回踩", "通道主升", "日线主升",
            )
        ) or cand.signal_kind in (
            "TAIL_LURKING", "open_is_low", "EXHAUSTION_LAUNCH", "EXHAUSTION_3V_BREAK",
            "MAIN_UPTREND_BASE_BREAK", "MAIN_UPTREND_PULLBACK", "MAIN_UPTREND_CHANNEL",
        )
        if cand.gradient >= 3 or is_defensive_buy:
            d_regime = -red_def_pen if red_def_pen > 0.0 else 0.0
        else:
            d_regime = -red_chase_pen if red_chase_pen > 0.0 else 0.0
    else:
        d_regime = 0.0

    # ST 非持仓买点降权防吵人
    if cand.direction == "BUY" and not cand.is_holding and "ST" in str(cand.name or "").upper() and st_pen > 0.0:
        d_regime -= st_pen

    # ⑤ 持续性确认分 (0~12)
    hits = (state.hit_count if state is not None else 0) + 1
    first_ts = state.first_seen_ts if (state is not None and state.first_seen_ts > 0) else (cand.ts or time.time())
    cur_ts = cand.ts or time.time()
    age_sec = max(0.0, cur_ts - first_ts)
    first_px = state.first_seen_price if (state is not None and state.first_seen_price > 0) else cand.price
    price_intact = (first_px <= 0.0 or cand.price <= 0.0 or cand.price >= first_px * 0.99)

    hhmmss = _hhmmss_int(cur_ts)
    is_auction_final = (92500 <= hhmmss < 93000)
    if hits >= 2 and price_intact:
        d_persist = 12.0 if (age_sec >= 15.0 or hits >= 3) else 10.0
    elif is_redlist or is_auction_final or cand.gradient >= 3 or n_src >= 2 or cand.is_holding or (cand.raw_score >= 90.0 and not is_low_watch):
        d_persist = 9.0
    elif cand.raw_score >= 84.0 and not is_low_watch:
        d_persist = 8.0
    else:
        d_persist = 2.0

    total = max(0.0, min(100.0, d_resonance + d_route + d_structure + d_regime + d_persist))
    breakdown = {
        "resonance": round(d_resonance, 1),
        "route": round(d_route, 1),
        "structure": round(d_structure, 1),
        "regime": round(d_regime, 1),
        "persist": round(d_persist, 1),
        "total": round(total, 1),
    }
    return round(total, 1), breakdown


def _threshold_for_regime(
    regime_snap: Optional[Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
) -> float:
    cfg = config if isinstance(config, dict) else DEFAULT_CONFIG
    light = str((regime_snap or {}).get("regime_light") or "YELLOW_SELECTIVE").upper()
    if light == "GREEN_OFFENSE":
        return _safe_float(cfg.get("threshold_green", 54.0), 54.0)
    if light == "RED_DEFENSE":
        return _safe_float(cfg.get("threshold_red", 65.0), 65.0)
    return _safe_float(cfg.get("threshold_yellow", 58.0), 58.0)


# ---------------------------------------------------------------------------
# 旧版 Spool 文本特征回填与结构化短键解析（兼容新旧格式）
# ---------------------------------------------------------------------------
_RE_VWAP_BIAS_PAREN = re.compile(r"(?:站稳均线|均线护城河)\(([+-]?\d+(?:\.\d+)?)%\)")
_RE_VWAP_BIAS_INLINE = re.compile(r"(?:距均|偏离均线|跌破均线)\s*([+-]?\d+(?:\.\d+)?)%")
_RE_VOL_RATIO = re.compile(r"(?:量比|量能)\s*([0-9]+(?:\.[0-9]+)?)")
_RE_DAY_PCT = re.compile(r"(?:涨幅|现幅[:：]?)\s*([+-]?\d+(?:\.\d+)?)%|\(([+-]?\d+(?:\.\d+)?)%,\s*买盘压强")
_RE_GRADIENT = re.compile(r"G([0-4])\b")
_RE_MULTIDIM = re.compile(r"多维:([^|()]+)")
_RE_OPEN_LOW = re.compile(r"开盘即最低|Open[≈=]Low|光脚加速|光脚均线|双加速")

_CONV_REPORT_COLS: List[str] = [
    "code", "name", "state", "q", "pq", "srcs", "dp", "vb", "vr", "g", "bc", "rc", "dec", "rsn",
]


def extract_metrics_from_text(reason: str) -> Dict[str, Any]:
    """从告警明文 reason 中正则回填缺失的结构化量价与共振特征（旧版 spool 离线回放专用）。"""
    txt = str(reason or "")
    out: Dict[str, Any] = {}
    if not txt:
        return out

    m_vb = _RE_VWAP_BIAS_PAREN.search(txt) or _RE_VWAP_BIAS_INLINE.search(txt)
    if m_vb:
        out["vwap_bias_pct"] = _safe_float(m_vb.group(1), 0.0)

    m_vr = _RE_VOL_RATIO.search(txt)
    if m_vr:
        out["vol_ratio"] = _safe_float(m_vr.group(1), 0.0)

    m_dp = _RE_DAY_PCT.search(txt)
    if m_dp:
        raw_dp = m_dp.group(1) if m_dp.group(1) is not None else m_dp.group(2)
        out["day_pct"] = _safe_float(raw_dp, 0.0)

    m_g = _RE_GRADIENT.search(txt)
    if m_g:
        out["gradient"] = int(m_g.group(1))

    m_md = _RE_MULTIDIM.search(txt)
    if m_md:
        parts = [p.strip() for p in m_md.group(1).split("+") if p.strip()]
        if parts:
            out["resonance_sources"] = tuple(parts)

    if "竞价观望" not in txt and _RE_OPEN_LOW.search(txt):
        out["is_open_low"] = True
    return out


def parse_candidate_from_spool_record(
    rec: Dict[str, Any],
    *,
    owner_override: Optional[str] = None,
) -> SignalCandidate:
    """从 spool 记录构筑 SignalCandidate：优先读取紧凑短键 detail，缺失时回填明文正则特征。"""
    det = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
    reason = str(rec.get("reason") or "")
    fallback = extract_metrics_from_text(reason)

    def _pick(keys: Tuple[str, ...], fb_key: str = "", default: Any = 0.0) -> Any:
        for k in keys:
            if k in det and det[k] not in (None, ""):
                return det[k]
            if k in rec and rec[k] not in (None, ""):
                return rec[k]
        if fb_key and fb_key in fallback:
            return fallback[fb_key]
        return default

    vb = _safe_float(_pick(("vb", "vwap_bias_pct", "vwap_bias"), "vwap_bias_pct", 0.0), 0.0)
    vr = _safe_float(_pick(("vr", "vol_ratio"), "vol_ratio", 0.0), 0.0)
    dp = _safe_float(_pick(("day_pct", "trigger_pct", "dp"), "day_pct", 0.0), 0.0)
    grad = int(_safe_float(_pick(("g", "gradient"), "gradient", 0), 0))
    ol_raw = _pick(("ol", "is_open_low"), "is_open_low", False)
    is_ol = bool(ol_raw)
    amt_yi = _safe_float(det.get("a"), 0.0)
    amt_yuan = amt_yi * 1e8 if amt_yi > 0.0 else _safe_float(_pick(("amount_yuan",), "", 0.0), 0.0)
    rs_raw = _pick(("rs", "resonance_sources"), "resonance_sources", ())
    if isinstance(rs_raw, str):
        rs_tuple = tuple(p.strip() for p in rs_raw.split("+") if p.strip())
    elif isinstance(rs_raw, (list, tuple, set)):
        rs_tuple = tuple(str(p).strip() for p in rs_raw if str(p).strip())
    else:
        rs_tuple = ()
    sec = str(_pick(("sec", "sector"), "", "") or "")
    src = str(rec.get("source") or "")
    tier = str(rec.get("priority_tier") or "")
    direction = "RISK" if (src == "潮汐退潮预警" or (owner_override == "tk" and tier == "P0_PROTECT")) else "BUY"
    if not owner_override and str(rec.get("owner") or "").lower() == "tk" and tier == "P0_PROTECT":
        direction = "RISK"

    return SignalCandidate(
        code=str(rec.get("code") or ""),
        name=str(rec.get("name") or rec.get("code") or ""),
        source=src,
        direction=direction,
        signal_kind=str(rec.get("signal_kind") or tier or src),
        reason=reason,
        raw_score=_safe_float(rec.get("score"), 0.0),
        price=_safe_float(_pick(("price", "trigger_price"), "", 0.0), 0.0),
        day_pct=dp,
        vwap_bias_pct=vb,
        vol_ratio=vr,
        amount_yuan=amt_yuan,
        is_open_low=is_ol,
        gradient=grad,
        resonance_sources=rs_tuple,
        sector=sec,
        ts=_safe_float(rec.get("ts"), 0.0),
        owner=str(owner_override or rec.get("owner") or "ats"),
        risk_level=2 if direction == "RISK" else 0,
    )


def load_daily_convergence_report(path: str | Path) -> Dict[str, Any]:
    """无损读取收敛池日报（支持列式 .json.zst / .json.gz 与旧版明文 .json）。"""
    from ats.fusion.shadow_compression import read_bytes_auto

    raw = read_bytes_auto(str(path))
    data = json.loads(raw.decode("utf-8"))
    if int(data.get("schema_ver") or 1) >= 2 and isinstance(data.get("cols"), list):
        cols = data["cols"]
        decoded_rows: List[Dict[str, Any]] = []
        for arr in (data.get("rows") or ()):
            d = dict(zip(cols, arr))
            st_code = str(d.get("state") or "")
            decoded_rows.append({
                "code": str(d.get("code") or ""),
                "name": str(d.get("name") or ""),
                "state": st_code,
                "state_label": _STATE_CN.get(st_code, st_code),
                "quality_score": _safe_float(d.get("q"), 0.0),
                "peak_quality": _safe_float(d.get("pq"), 0.0),
                "sources": str(d.get("srcs") or ""),
                "day_pct": _safe_float(d.get("dp"), 0.0),
                "vwap_bias_pct": _safe_float(d.get("vb"), 0.0),
                "vol_ratio": _safe_float(d.get("vr"), 0.0),
                "gradient": int(_safe_float(d.get("g"), 0)),
                "buy_broadcasts": int(_safe_float(d.get("bc"), 0)),
                "risk_broadcasts": int(_safe_float(d.get("rc"), 0)),
                "last_decision": str(d.get("dec") or ""),
                "last_reason": str(d.get("rsn") or ""),
            })
        return {
            "schema_ver": int(data["schema_ver"]),
            "report_day": data.get("report_day", ""),
            "generated_at": data.get("generated_at", ""),
            "summary": data.get("summary") or {},
            "rows": decoded_rows,
        }
    return data


# ---------------------------------------------------------------------------
# 核心单例：SignalConvergenceHub
# ---------------------------------------------------------------------------
class SignalConvergenceHub:
    """全局信号收敛中枢（线程安全单例，TK / ATS 共享同一套契约）。"""

    _instance: Optional["SignalConvergenceHub"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "SignalConvergenceHub":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset_for_testing(cls) -> None:
        with cls._instance_lock:
            cls._instance = None

    def __init__(
        self,
        *,
        config_override: Optional[Dict[str, Any]] = None,
        config_path: Optional[str | Path] = None,
    ):
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._day: str = ""
        self._config_path: Optional[Path] = Path(config_path) if config_path is not None else None
        self._config: Dict[str, Any] = dict(DEFAULT_CONFIG)
        self._config_version: int = 0
        self._load_config()
        if config_override:
            self._config.update(_sanitize_config_updates(config_override))
            self._config_version += 1

        # 单股内部监控状态池
        self._pool: Dict[str, StockMonitorState] = {}
        # 板块退潮聚合状态
        self._sector_ebb_counts: Dict[str, int] = {}
        self._sector_ebb_last_fs: Dict[str, float] = {}
        self._sector_ebb_last_vb: Dict[str, float] = {}
        self._last_macro_ebb_ts: float = 0.0
        self._macro_ebb_daily_count: int = 0

        # 全局节拍软预算与近期播报内容环缓冲
        self._emit_timestamps_non_p0: Deque[float] = collections.deque(maxlen=256)
        self._recent_emits: Deque[Dict[str, Any]] = collections.deque(maxlen=80)
        self._daily_non_p0_emits: int = 0
        self._daily_reserved_emits: int = 0
        self._daily_first_emits: int = 0
        self._daily_progression_emits: int = 0
        self._daily_risk_emits: int = 0
        self._daily_suppressed: Dict[str, int] = {}

        # 自适应节拍跟进状态
        self._last_adapt_ts: float = 0.0
        self._last_adapt_desc: str = ""
        self._adapt_count: int = 0

        # TTL 缓存的实证 route_scorecard
        self._scorecard_cache: Dict[str, Dict[str, Any]] = {}
        self._scorecard_loaded_mono: float = 0.0
        self._scorecard_loading: bool = False

        # ATS 心跳缓存（供 TK tk_defer_buy_voice_to_ats 使用）
        self._ats_alive_cache: Tuple[float, bool] = (0.0, False)

    def _effective_config_path(self) -> Path:
        if self._config_path is not None:
            return self._config_path
        return _resolve_conf_path("signal_convergence_config.json")

    def _load_config(self) -> None:
        if self._config_path is None and bool(os.environ.get("PYTEST_CURRENT_TEST")):
            return
        try:
            cfg_path = self._effective_config_path()
            if cfg_path.is_file():
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._config.update(_sanitize_config_updates(raw))
        except Exception as exc:
            logger.debug("[ConvergenceHub] load config skipped: %s", exc)

    def save_config(self, config_path: Optional[str | Path] = None) -> Path:
        """线程安全、原子落盘 UTF-8 无 BOM JSON 配置文件。"""
        with self._lock:
            payload = dict(self._config)
            target = Path(config_path) if config_path is not None else self._effective_config_path()
        with self._io_lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".conv_cfg_",
                suffix=".tmp",
                dir=str(target.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
                os.replace(tmp_name, target)
            except Exception:
                try:
                    if os.path.exists(tmp_name):
                        os.remove(tmp_name)
                except OSError:
                    pass
                raise
        return target

    def get_config(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._config)

    def update_config(
        self,
        updates: Dict[str, Any],
        *,
        persist: bool = False,
    ) -> Dict[str, Any]:
        clean = _sanitize_config_updates(updates)
        with self._lock:
            if clean:
                self._config.update(clean)
                self._config_version += 1
            snap = dict(self._config)
        if persist:
            try:
                self.save_config()
            except Exception as exc:
                logger.warning("[ConvergenceHub] save config failed: %s", exc)
        return snap

    def reset_config(self, *, persist: bool = False) -> Dict[str, Any]:
        with self._lock:
            self._config = dict(DEFAULT_CONFIG)
            self._config_version += 1
            snap = dict(self._config)
        if persist:
            try:
                self.save_config()
            except Exception as exc:
                logger.warning("[ConvergenceHub] reset config save failed: %s", exc)
        return snap

    def _record_recent_emit(
        self,
        *,
        ts: float,
        code: str,
        name: str,
        source: str,
        decision_code: str,
        direction: str,
        quality_score: float,
        day_pct: float,
        reason: str,
        progression_tag: str = "",
        regime_light: str = "",
    ) -> None:
        self._recent_emits.append({
            "ts": float(ts),
            "time_str": time.strftime("%H:%M:%S", time.localtime(ts)),
            "code": _norm_code6(code),
            "name": str(name or code or ""),
            "source": str(source or ""),
            "decision_code": str(decision_code or ""),
            "kind_label": _EMIT_KIND_CN.get(str(decision_code or ""), str(direction or "")),
            "direction": str(direction or ""),
            "quality_score": round(_safe_float(quality_score, 0.0), 1),
            "day_pct": round(_safe_float(day_pct, 0.0), 2),
            "progression_tag": str(progression_tag or ""),
            "reason": str(reason or ""),
            "regime_light": str(regime_light or ""),
        })

    def _reset_if_new_day(self, day: str) -> None:
        if day and day != self._day:
            self._day = day
            self._pool.clear()
            self._sector_ebb_counts.clear()
            self._sector_ebb_last_fs.clear()
            self._sector_ebb_last_vb.clear()
            self._last_macro_ebb_ts = 0.0
            self._macro_ebb_daily_count = 0
            self._emit_timestamps_non_p0.clear()
            self._recent_emits.clear()
            self._daily_non_p0_emits = 0
            self._daily_reserved_emits = 0
            self._daily_first_emits = 0
            self._daily_progression_emits = 0
            self._daily_risk_emits = 0
            self._daily_suppressed.clear()
            self._last_adapt_ts = 0.0
            self._last_adapt_desc = ""
            self._adapt_count = 0

    def _bump_suppressed(self, code: str) -> None:
        self._daily_suppressed[code] = self._daily_suppressed.get(code, 0) + 1

    @staticmethod
    def _get_cached_regime_snapshot() -> Optional[Dict[str, Any]]:
        """纯内存读取生态快照缓存，绝不触发磁盘 refresh。"""
        try:
            from ats.market_regime_and_trap_evaluator import MarketRegimeTrapEvaluator
            inst = getattr(MarketRegimeTrapEvaluator, "_instance", None)
            if inst is None:
                return None
            snap = getattr(inst, "_last_snapshot", None)
            return dict(snap) if isinstance(snap, dict) else None
        except Exception:
            return None

    def _get_scorecard_map(self) -> Dict[str, Dict[str, Any]]:
        """TTL=300s 内存缓存 route_scorecard；后台刷新防阻塞 UI 主线程。"""
        now_mono = time.monotonic()
        if self._scorecard_cache and (now_mono - self._scorecard_loaded_mono) < 300.0:
            return self._scorecard_cache
        if self._scorecard_loading or bool(os.environ.get("PYTEST_CURRENT_TEST")):
            return self._scorecard_cache
        if (now_mono - self._scorecard_loaded_mono) < 60.0 and self._scorecard_loaded_mono > 0:
            return self._scorecard_cache
        self._scorecard_loading = True
        self._scorecard_loaded_mono = now_mono

        def _bg_load() -> None:
            try:
                from ats.unified_signal_ledger import get_unified_ledger
                rows = get_unified_ledger().query_route_scorecard()
                mapping: Dict[str, Dict[str, Any]] = {}
                for r in (rows or ()):
                    rid = str(r.get("route_id") or "").strip()
                    if not rid:
                        continue
                    mapping[rid] = dict(r)
                    if ":" in rid:
                        short = rid.split(":", 1)[1]
                        if short not in mapping:
                            mapping[short] = dict(r)
                with self._lock:
                    self._scorecard_cache = mapping
            except Exception as exc:
                logger.debug("[ConvergenceHub] refresh scorecard skipped: %s", exc)
            finally:
                with self._lock:
                    self._scorecard_loading = False

        threading.Thread(target=_bg_load, name="ConvergenceScorecardLoad", daemon=True).start()
        return self._scorecard_cache

    def _is_ats_alive(self, now_ts: float) -> bool:
        """轻量检测 ATS 近期是否活跃（供 TK 开关 tk_defer_buy_voice_to_ats 使用）。"""
        cached_ts, cached_val = self._ats_alive_cache
        if (now_ts - cached_ts) < 30.0:
            return cached_val
        alive = False
        try:
            day = _day_str(now_ts)
            spool_p = _resolve_app_root() / "logs" / "signal_tracking" / "spool" / f"spool_alerts_ats_{day}.jsonl"
            if spool_p.is_file() and (now_ts - spool_p.stat().st_mtime) < 180.0:
                alive = True
        except Exception:
            alive = False
        self._ats_alive_cache = (now_ts, alive)
        return alive

    def _ensure_state(self, cand: SignalCandidate, now_ts: float) -> StockMonitorState:
        code = _norm_code6(cand.code)
        st = self._pool.get(code)
        if st is None:
            st = StockMonitorState(
                code=code,
                name=str(cand.name or code).strip(),
                first_seen_ts=now_ts,
                last_seen_ts=now_ts,
                first_seen_price=_safe_float(cand.price, 0.0),
            )
            self._pool[code] = st
        if cand.name and (not st.name or st.name == st.code):
            st.name = str(cand.name).strip()
        st.last_seen_ts = now_ts
        st.hit_count += 1
        if cand.source:
            st.distinct_sources.add(str(cand.source))
        for s in (cand.resonance_sources or ()):
            if s:
                st.distinct_sources.add(str(s))
        if cand.signal_kind:
            st.distinct_kinds.add(str(cand.signal_kind))
        if cand.price > 0:
            if st.first_seen_price <= 0:
                st.first_seen_price = cand.price
            st.latest_price = cand.price
        if cand.day_pct != 0.0 or st.latest_pct == 0.0:
            st.latest_pct = cand.day_pct
        if cand.vwap_bias_pct != 0.0 or cand.vwap > 0:
            st.latest_vwap_bias = cand.vwap_bias_pct
        if cand.vol_ratio > 0:
            st.latest_vol_ratio = cand.vol_ratio
        if cand.amount_yuan > 0:
            st.latest_amount_yuan = cand.amount_yuan
        if cand.gradient > st.latest_gradient or cand.source in ("潮汐捕手", "多日捕手", "潮汐生态接替", "潮汐钟摆V3"):
            st.latest_gradient = max(0, int(cand.gradient))
        if cand.sector:
            st.latest_sector = str(cand.sector)
        return st

    def _is_reserved_priority_first_emit(
        self,
        cand: SignalCandidate,
        q_score: float,
        *,
        sealed_now: bool = False,
    ) -> bool:
        """高分首次突破或核心策略高分首报保留独立保底通道，防止被早盘高频普通信号吃光预算。"""
        if sealed_now or cand.direction != "BUY":
            return False
        res_min = _safe_float(self._config.get("reserved_high_score_min", 75.0), 75.0)
        if q_score >= res_min:
            return True
        if cand.source in _CORE_PRIORITY_SOURCES and q_score >= max(58.0, res_min - 7.0):
            return True
        return False

    def _check_budget(
        self,
        now_ts: float,
        *,
        is_p0: bool,
        is_elite_bypass: bool,
        is_reserved: bool = False,
    ) -> Tuple[bool, bool]:
        """节拍软预算检查，返回 (allowed, used_reserved_lane)。"""
        if is_p0:
            return True, False
        # 清理过期滑动窗
        cutoff_600 = now_ts - 600.0
        while self._emit_timestamps_non_p0 and self._emit_timestamps_non_p0[0] < cutoff_600:
            self._emit_timestamps_non_p0.popleft()
        soft_budget = int(self._config["daily_soft_budget"])
        normal_ok = True
        if self._daily_non_p0_emits >= soft_budget:
            normal_ok = False
        elif len(self._emit_timestamps_non_p0) >= int(self._config["window_600s_max"]):
            normal_ok = False
        else:
            c60 = sum(1 for t in self._emit_timestamps_non_p0 if (now_ts - t) < 60.0)
            if c60 >= int(self._config["window_60s_max"]):
                normal_ok = False
        if normal_ok:
            return True, False
        # 独立保底通道：高分首次突破 / 核心策略首报不受普通预算耗尽锁死
        res_cap = int(self._config.get("reserved_daily_cap", 100))
        if is_reserved and res_cap > 0 and self._daily_reserved_emits < res_cap:
            return True, True
        if is_elite_bypass and self._daily_non_p0_emits < (soft_budget + 10):
            return True, False
        return False, False

    def _record_non_p0_emit(self, now_ts: float) -> None:
        self._emit_timestamps_non_p0.append(now_ts)
        self._daily_non_p0_emits += 1

    def _check_buy_progression(
        self,
        st: StockMonitorState,
        cand: SignalCandidate,
        now_ts: float,
    ) -> Tuple[bool, str, str]:
        """检验买点递进门禁，返回 (allowed, decision_code, progression_tag)。"""
        cap = int(self._config["buy_daily_cap"])
        if st.buy_broadcast_count >= cap:
            st.state = "SATURATED"
            return False, "SUPPRESS_CAP", ""

        sealed_now = bool(cand.is_sealed_limit or (cand.day_pct > 0 and _is_sealed_limit_pct(cand.code, cand.day_pct)))
        is_re_seal = any(k in str(cand.reason or "") for k in ("炸板回封", "回封"))
        if sealed_now and st.last_buy_sealed and not is_re_seal:
            st.state = "SATURATED"
            return False, "SUPPRESS_SEALED", ""

        elapsed = now_ts - st.last_buy_ts
        step_pct = 4.0 if _is_wide_limit_board(cand.code) else 2.5
        has_grad_upgrade = (cand.gradient > st.last_buy_gradient and cand.gradient >= 3)
        cur_sources = set(cand.resonance_sources or ())
        if cand.source:
            cur_sources.add(cand.source)
        new_sources = cur_sources - st.last_buy_sources
        has_new_source = bool(new_sources) and len(cur_sources) >= 2

        min_interval = (
            float(self._config["buy_upgrade_interval_sec"])
            if (has_grad_upgrade or has_new_source or is_re_seal)
            else float(self._config["buy_progression_interval_sec"])
        )
        if elapsed < min_interval:
            return False, "SUPPRESS_NO_PROGRESSION", ""

        # 硬核增量证据（4 选 1）
        delta_pct = cand.day_pct - st.last_buy_pct
        vb_ok = (cand.vwap <= 0.0 and cand.vwap_bias_pct == 0.0) or (cand.vwap_bias_pct >= -0.3)
        if delta_pct >= step_pct and not sealed_now and vb_ok:
            return True, "EMIT_PROGRESSION", f"【价升推进+{delta_pct:.1f}%】"

        vol_boost = (
            cand.vol_ratio >= max(1.8, st.last_buy_vol_ratio * 1.25)
            if (cand.vol_ratio > 0 and st.last_buy_vol_ratio > 0)
            else False
        )
        amt_boost = (
            (cand.amount_yuan - st.last_buy_amount_yuan) >= 0.8e8
            if (cand.amount_yuan > 0 and st.last_buy_amount_yuan > 0)
            else False
        )
        px_higher = (st.last_buy_price <= 0.0 or cand.price <= 0.0 or cand.price >= st.last_buy_price * 1.005)
        if (vol_boost or amt_boost) and px_higher:
            tag = f"【放量延续{cand.vol_ratio:.1f}x】" if vol_boost else "【放量承接】"
            return True, "EMIT_PROGRESSION", tag

        if has_grad_upgrade:
            return True, "EMIT_PROGRESSION", f"【共振升级G{cand.gradient}】"

        if has_new_source:
            return True, "EMIT_PROGRESSION", "【多源印证】"

        reason_s = str(cand.reason or "")
        for kw in _STAGE_UPGRADE_KEYWORDS:
            if kw in reason_s and kw not in st.last_buy_reason:
                return True, "EMIT_PROGRESSION", f"【{kw}】"

        # 冷却已到但无任何质量/量能实质推进 → 进入饱和静默
        st.state = "SATURATED"
        return False, "SUPPRESS_NO_PROGRESSION", ""

    def _stamp_buy_anchor(self, st: StockMonitorState, cand: SignalCandidate, now_ts: float, tag: str) -> None:
        st.buy_broadcast_count += 1
        st.last_buy_ts = now_ts
        st.last_buy_price = cand.price if cand.price > 0 else st.latest_price
        st.last_buy_pct = cand.day_pct
        st.last_buy_vol_ratio = cand.vol_ratio
        st.last_buy_amount_yuan = cand.amount_yuan
        st.last_buy_gradient = max(st.last_buy_gradient, int(cand.gradient))
        if cand.source:
            st.last_buy_sources.add(cand.source)
        for s in (cand.resonance_sources or ()):
            if s:
                st.last_buy_sources.add(str(s))
        st.last_buy_sealed = bool(cand.is_sealed_limit or (cand.day_pct > 0 and _is_sealed_limit_pct(cand.code, cand.day_pct)))
        st.last_buy_reason = str(cand.reason or "")
        st.last_progression_tag = tag
        st.state = "QUALIFIED" if st.buy_broadcast_count == 1 else "PROGRESSED"

    def evaluate_and_admit(
        self,
        cand: SignalCandidate,
        *,
        regime_snap: Optional[Dict[str, Any]] = None,
        scorecard_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> ConvergenceDecision:
        """统一评估并裁决单条信号候选：入池 → 质量评分 → 递进门禁 → 节拍软预算。"""
        now_ts = float(cand.ts if cand.ts > 0 else time.time())
        day = _day_str(now_ts)

        with self._lock:
            self._reset_if_new_day(day)
            st = self._ensure_state(cand, now_ts)

            # 强行放行（测试/人工演示）
            if cand.is_force:
                st.last_decision = "EMIT_FIRST"
                st.last_reason = cand.reason
                self._record_recent_emit(
                    ts=now_ts,
                    code=cand.code,
                    name=cand.name,
                    source=cand.source,
                    decision_code="EMIT_FIRST",
                    direction=cand.direction,
                    quality_score=max(cand.raw_score, 85.0),
                    day_pct=cand.day_pct,
                    reason=cand.reason,
                )
                return ConvergenceDecision(
                    admit=True,
                    decision_code="EMIT_FIRST",
                    quality_score=max(cand.raw_score, 85.0),
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                    priority_hint=1 if cand.direction == "RISK" else 2,
                )

            # 1. 盘前集合竞价撤单期 (09:15:00 ~ 09:24:59)：只入池观察，静默不发声
            hhmmss = _hhmmss_int(now_ts)
            if 91500 <= hhmmss < 92500 and not cand.is_holding:
                st.state = "CANDIDATE"
                st.last_decision = "SUPPRESS_PREOPEN"
                st.last_reason = "竞价撤单期静默入池"
                self._bump_suppressed("SUPPRESS_PREOPEN")
                return ConvergenceDecision(
                    admit=False,
                    decision_code="SUPPRESS_PREOPEN",
                    quality_score=cand.raw_score,
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                )

            # 2. TK 开关：若开启 tk_defer_buy_voice_to_ats 且 ATS 活跃，非持仓买点由 ATS 统一播报
            if (
                cand.owner == "tk"
                and cand.direction == "BUY"
                and not cand.is_holding
                and bool(self._config.get("tk_defer_buy_voice_to_ats", False))
                and self._is_ats_alive(now_ts)
            ):
                st.last_decision = "SUPPRESS_BUDGET"
                st.last_reason = "已交由ATS统一播报"
                self._bump_suppressed("SUPPRESS_DEFER_ATS")
                return ConvergenceDecision(
                    admit=False,
                    decision_code="SUPPRESS_BUDGET",
                    quality_score=st.latest_quality,
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                )

            # 3. 风险 / 防守方向（RISK）快车道
            if cand.direction == "RISK":
                reason_s = str(cand.reason or "")
                is_explicit_p0 = cand.is_holding or any(kw in reason_s for kw in _P0_PROTECT_KEYWORDS)
                # 非持仓普通杂毛的走弱观察一律静默
                if (
                    not is_explicit_p0
                    and not cand.is_favorite
                    and not (cand.source == "TDX自选监控")
                    and cand.gradient < 3
                    and any(kw in reason_s for kw in _TK_NON_HOLDING_NOISE_KEYWORDS)
                ):
                    st.last_decision = "SUPPRESS_NON_HOLDING_NOISE"
                    st.last_reason = "非持仓走弱观察静默"
                    self._bump_suppressed("SUPPRESS_NON_HOLDING_NOISE")
                    return ConvergenceDecision(
                        admit=False,
                        decision_code="SUPPRESS_NON_HOLDING_NOISE",
                        quality_score=cand.raw_score,
                        state=st.state,
                        merged_reason=cand.reason,
                        merged_name=cand.name,
                    )
                if not is_explicit_p0 and not cand.is_favorite and not (cand.source == "TDX自选监控") and cand.gradient < 3:
                    st.last_decision = "SUPPRESS_NON_HOLDING_NOISE"
                    st.last_reason = "非强股退潮静默"
                    self._bump_suppressed("SUPPRESS_NON_HOLDING_NOISE")
                    return ConvergenceDecision(
                        admit=False,
                        decision_code="SUPPRESS_NON_HOLDING_NOISE",
                        quality_score=cand.raw_score,
                        state=st.state,
                        merged_reason=cand.reason,
                        merged_name=cand.name,
                    )

                r_lvl = max(1, int(cand.risk_level or (2 if any(k in reason_s for k in ("破位", "止损", "清仓", "顶部风险")) else 1)))
                is_hard_stop = bool(cand.is_holding and any(k in reason_s for k in ("硬止损", "破位止损", "买错立斩", "清仓")))
                is_obs_followup = bool(
                    cand.source == "TDX自选监控"
                    and cand.observe_followup in ("OBSERVE_ESCALATED", "OBSERVE_EXPIRED")
                )
                if st.risk_broadcast_count >= 1:
                    r_cap = max(int(self._config["risk_daily_cap"]), 6) if is_obs_followup else int(self._config["risk_daily_cap"])
                    if st.risk_broadcast_count >= r_cap and not is_hard_stop:
                        st.last_decision = "SUPPRESS_CAP"
                        st.last_reason = f"风控已报满{r_cap}次"
                        self._bump_suppressed("SUPPRESS_CAP")
                        return ConvergenceDecision(
                            admit=False,
                            decision_code="SUPPRESS_CAP",
                            quality_score=cand.raw_score,
                            state=st.state,
                            merged_reason=cand.reason,
                            merged_name=cand.name,
                        )
                    min_r_cd = float(self._config["risk_holding_interval_sec"] if cand.is_holding else self._config["risk_non_holding_interval_sec"])
                    if not is_obs_followup and (now_ts - st.last_risk_ts) < min_r_cd:
                        st.last_decision = "SUPPRESS_NO_PROGRESSION"
                        st.last_reason = "风控冷却中"
                        self._bump_suppressed("SUPPRESS_NO_PROGRESSION")
                        return ConvergenceDecision(
                            admit=False,
                            decision_code="SUPPRESS_NO_PROGRESSION",
                            quality_score=cand.raw_score,
                            state=st.state,
                            merged_reason=cand.reason,
                            merged_name=cand.name,
                        )
                    level_up = r_lvl > st.last_risk_level
                    drop_worse = (st.last_risk_pct - cand.day_pct) >= 2.5 if (cand.day_pct != 0 or st.last_risk_pct != 0) else False
                    if not (level_up or drop_worse or is_hard_stop or is_obs_followup):
                        st.last_decision = "SUPPRESS_NO_PROGRESSION"
                        st.last_reason = "风控无恶化增量"
                        self._bump_suppressed("SUPPRESS_NO_PROGRESSION")
                        return ConvergenceDecision(
                            admit=False,
                            decision_code="SUPPRESS_NO_PROGRESSION",
                            quality_score=cand.raw_score,
                            state=st.state,
                            merged_reason=cand.reason,
                            merged_name=cand.name,
                        )

                st.risk_broadcast_count += 1
                st.last_risk_ts = now_ts
                st.last_risk_level = max(st.last_risk_level, r_lvl)
                st.last_risk_price = cand.price
                st.last_risk_pct = cand.day_pct
                st.state = "RISK_ACTIVE"
                st.last_decision = "EMIT_RISK"
                st.last_reason = cand.reason
                self._daily_risk_emits += 1
                self._record_recent_emit(
                    ts=now_ts,
                    code=cand.code,
                    name=cand.name,
                    source=cand.source,
                    decision_code="EMIT_RISK",
                    direction=cand.direction,
                    quality_score=max(cand.raw_score, 90.0),
                    day_pct=cand.day_pct,
                    reason=cand.reason,
                )
                return ConvergenceDecision(
                    admit=True,
                    decision_code="EMIT_RISK",
                    quality_score=max(cand.raw_score, 90.0),
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                    priority_hint=1,
                )

            # 4. BUY 方向：五维质量评估
            reg = regime_snap if regime_snap is not None else self._get_cached_regime_snapshot()
            reg_light = str((reg or {}).get("regime_light") or "YELLOW_SELECTIVE").upper()
            sc_map = scorecard_map if scorecard_map is not None else self._get_scorecard_map()
            q_score, breakdown = evaluate_signal_quality(st, cand, reg, sc_map, config=self._config)
            st.latest_quality = q_score
            if q_score > st.peak_quality:
                st.peak_quality = q_score
            st.quality_breakdown = breakdown

            # 非持仓噪音文本直接拦截（BUY 方向仍拦截混入的走弱观察/禁止追高/日线缩量企稳）
            _buy_rsn = str(cand.reason or "")
            if not cand.is_holding and not (cand.source == "TDX自选监控" and cand.is_favorite) and (
                any(kw in _buy_rsn for kw in _TK_NON_HOLDING_NOISE_KEYWORDS)
                or ("[日线]" in _buy_rsn and ("极度缩量" in _buy_rsn or "支撑位企稳" in _buy_rsn))
                or "走弱观察" in _buy_rsn
                or "禁止追高" in _buy_rsn
            ):
                st.last_decision = "SUPPRESS_NON_HOLDING_NOISE"
                st.last_reason = "非持仓低价值文本"
                self._bump_suppressed("SUPPRESS_NON_HOLDING_NOISE")
                return ConvergenceDecision(
                    admit=False,
                    decision_code="SUPPRESS_NON_HOLDING_NOISE",
                    quality_score=q_score,
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                    breakdown=breakdown,
                )

            # 竞价观望/低分直接拦在池内
            if _is_low_auction_watch(cand):
                st.state = "CANDIDATE"
                st.last_decision = "SUPPRESS_LOW_QUALITY"
                st.last_reason = "竞价观望或低分留池"
                self._bump_suppressed("SUPPRESS_LOW_QUALITY")
                return ConvergenceDecision(
                    admit=False,
                    decision_code="SUPPRESS_LOW_QUALITY",
                    quality_score=q_score,
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                    breakdown=breakdown,
                )

            threshold = _threshold_for_regime(reg, self._config)
            # 5. 已播过买点 → 走持续性/质量递进门禁
            if st.buy_broadcast_count >= 1:
                is_obs_buy_fu = bool(
                    cand.source == "TDX自选监控"
                    and cand.observe_followup in ("OBSERVE_ESCALATED", "OBSERVE_EXPIRED")
                )
                allowed, d_code, p_tag = self._check_buy_progression(st, cand, now_ts)
                if not allowed and is_obs_buy_fu and d_code == "SUPPRESS_NO_PROGRESSION":
                    buy_fu_cap = max(int(self._config["buy_daily_cap"]), 5)
                    if st.buy_broadcast_count < buy_fu_cap:
                        allowed = True
                        p_tag = "【继续观察·异动升级】" if cand.observe_followup == "OBSERVE_ESCALATED" else "【继续观察·复查提醒】"
                if not allowed:
                    st.last_decision = d_code
                    st.last_reason = {
                        "SUPPRESS_CAP": "已达当日买点上限",
                        "SUPPRESS_SEALED": "封死涨停静默观察",
                        "SUPPRESS_NO_PROGRESSION": "无量价/共振递进增量",
                    }.get(d_code, d_code)
                    self._bump_suppressed(d_code)
                    return ConvergenceDecision(
                        admit=False,
                        decision_code=d_code,
                        quality_score=q_score,
                        state=st.state,
                        merged_reason=cand.reason,
                        merged_name=cand.name,
                        breakdown=breakdown,
                    )
                if q_score < (threshold - 4.0):
                    st.last_decision = "SUPPRESS_LOW_QUALITY"
                    st.last_reason = f"递进质量分{q_score:.0f}<{threshold-4:.0f}"
                    self._bump_suppressed("SUPPRESS_LOW_QUALITY")
                    return ConvergenceDecision(
                        admit=False,
                        decision_code="SUPPRESS_LOW_QUALITY",
                        quality_score=q_score,
                        state=st.state,
                        merged_reason=cand.reason,
                        merged_name=cand.name,
                        breakdown=breakdown,
                    )
                is_elite = (q_score >= 90.0 and (cand.gradient >= 4 or _is_redlist_candidate(cand)))
                b_ok, _ = self._check_budget(now_ts, is_p0=False, is_elite_bypass=is_elite, is_reserved=False)
                if not b_ok:
                    st.last_decision = "SUPPRESS_BUDGET"
                    st.last_reason = "节拍软预算暂缓"
                    self._bump_suppressed("SUPPRESS_BUDGET")
                    return ConvergenceDecision(
                        admit=False,
                        decision_code="SUPPRESS_BUDGET",
                        quality_score=q_score,
                        state=st.state,
                        merged_reason=cand.reason,
                        merged_name=cand.name,
                        breakdown=breakdown,
                    )
                self._stamp_buy_anchor(st, cand, now_ts, p_tag)
                self._record_non_p0_emit(now_ts)
                self._daily_progression_emits += 1
                merged_rsn = f"{p_tag}{cand.reason}" if p_tag and p_tag not in cand.reason else cand.reason
                st.last_decision = "EMIT_PROGRESSION"
                st.last_reason = p_tag or merged_rsn[:40]
                self._record_recent_emit(
                    ts=now_ts,
                    code=cand.code,
                    name=cand.name,
                    source=cand.source,
                    decision_code="EMIT_PROGRESSION",
                    direction=cand.direction,
                    quality_score=q_score,
                    day_pct=cand.day_pct,
                    reason=merged_rsn,
                    progression_tag=p_tag,
                    regime_light=reg_light,
                )
                return ConvergenceDecision(
                    admit=True,
                    decision_code="EMIT_PROGRESSION",
                    quality_score=q_score,
                    state=st.state,
                    progression_tag=p_tag,
                    merged_reason=merged_rsn,
                    merged_name=cand.name,
                    priority_hint=2,
                    breakdown=breakdown,
                )

            # 6. 首次放行评估：已封死涨停但非首封/回封 → 显式标记 SATURATED + SUPPRESS_SEALED
            sealed_now = bool(cand.is_sealed_limit or (cand.day_pct > 0 and _is_sealed_limit_pct(cand.code, cand.day_pct)))
            is_re_seal = any(k in str(cand.reason or "") for k in ("炸板回封", "回封", "首封"))
            if sealed_now and not is_re_seal and not cand.is_holding:
                st.state = "SATURATED"
                st.last_decision = "SUPPRESS_SEALED"
                st.last_reason = "已封死涨停静默观察"
                self._bump_suppressed("SUPPRESS_SEALED")
                return ConvergenceDecision(
                    admit=False,
                    decision_code="SUPPRESS_SEALED",
                    quality_score=q_score,
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                    breakdown=breakdown,
                )

            if q_score < threshold:
                yellow_base = _safe_float(self._config.get("threshold_yellow", 58.0), 58.0)
                d_code = "SUPPRESS_REGIME" if (reg_light == "RED_DEFENSE" and q_score >= yellow_base) else "HOLD_IN_POOL"
                st.state = "CANDIDATE"
                st.last_decision = d_code
                st.last_reason = f"质量分{q_score:.0f}<{threshold:.0f}留池观察"
                self._bump_suppressed(d_code)
                if bool(self._config.get("auto_adapt_enabled", False)):
                    self.maybe_auto_adapt(now_ts=now_ts, regime_snap=reg, force=False, persist=True)
                return ConvergenceDecision(
                    admit=False,
                    decision_code=d_code,
                    quality_score=q_score,
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                    breakdown=breakdown,
                )

            is_elite = (q_score >= 90.0 and (cand.gradient >= 4 or _is_redlist_candidate(cand)))
            is_reserved = self._is_reserved_priority_first_emit(cand, q_score, sealed_now=sealed_now)
            b_ok, used_reserved = self._check_budget(
                now_ts,
                is_p0=False,
                is_elite_bypass=is_elite,
                is_reserved=is_reserved,
            )
            if not b_ok:
                st.last_decision = "SUPPRESS_BUDGET"
                st.last_reason = "节拍软预算暂缓"
                self._bump_suppressed("SUPPRESS_BUDGET")
                return ConvergenceDecision(
                    admit=False,
                    decision_code="SUPPRESS_BUDGET",
                    quality_score=q_score,
                    state=st.state,
                    merged_reason=cand.reason,
                    merged_name=cand.name,
                    breakdown=breakdown,
                )

            p_tag = "【保底首报】" if used_reserved else "【首报确认】"
            self._stamp_buy_anchor(st, cand, now_ts, p_tag)
            if used_reserved:
                self._daily_reserved_emits += 1
                self._emit_timestamps_non_p0.append(now_ts)
            else:
                self._record_non_p0_emit(now_ts)
            self._daily_first_emits += 1
            st.last_decision = "EMIT_FIRST"
            st.last_reason = f"保底通道{q_score:.0f}达标放行" if used_reserved else f"质量{q_score:.0f}达标放行"
            self._record_recent_emit(
                ts=now_ts,
                code=cand.code,
                name=cand.name,
                source=cand.source,
                decision_code="EMIT_FIRST",
                direction=cand.direction,
                quality_score=q_score,
                day_pct=cand.day_pct,
                reason=cand.reason,
                progression_tag=p_tag,
                regime_light=reg_light,
            )
            if bool(self._config.get("auto_adapt_enabled", False)):
                self.maybe_auto_adapt(now_ts=now_ts, regime_snap=reg, force=False, persist=True)
            return ConvergenceDecision(
                admit=True,
                decision_code="EMIT_FIRST",
                quality_score=q_score,
                state=st.state,
                progression_tag=p_tag,
                merged_reason=cand.reason,
                merged_name=cand.name,
                priority_hint=2,
                breakdown=breakdown,
            )

    def aggregate_macro_ebb(
        self,
        events: Sequence[Dict[str, Any]],
        *,
        now_ts: Optional[float] = None,
        is_force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """将同窗多个板块/群体退潮事件压缩为至多 1 条聚合摘要并全局节流。"""
        if not events:
            return None
        ts = float(now_ts if now_ts is not None else time.time())
        day = _day_str(ts)

        with self._lock:
            self._reset_if_new_day(day)
            if not is_force:
                if self._macro_ebb_daily_count >= int(self._config["macro_ebb_daily_cap"]):
                    self._bump_suppressed("SUPPRESS_MACRO_CAP")
                    return None
                if self._last_macro_ebb_ts > 0 and (ts - self._last_macro_ebb_ts) < float(self._config["macro_ebb_cooldown_sec"]):
                    self._bump_suppressed("SUPPRESS_MACRO_COOLDOWN")
                    return None

            sec_cap = int(self._config["sector_ebb_daily_cap"])
            accepted: List[Dict[str, Any]] = []
            seen_sec: Set[str] = set()
            for evt in events:
                sec = str(evt.get("new_sector") or evt.get("sector") or "").strip()
                if not sec or sec in seen_sec:
                    continue
                fs = _safe_float(evt.get("follow_strength"), 0.0)
                vb = _safe_float(evt.get("vwap_bias") or evt.get("avg_vwap_bias"), 0.0)
                if not is_force:
                    cnt = self._sector_ebb_counts.get(sec, 0)
                    if cnt >= sec_cap:
                        continue
                    if cnt >= 1:
                        last_fs = self._sector_ebb_last_fs.get(sec, fs)
                        last_vb = self._sector_ebb_last_vb.get(sec, vb)
                        if (last_fs - fs) < 15.0 and (last_vb - vb) < 1.0:
                            continue
                seen_sec.add(sec)
                accepted.append(evt)

            if not accepted:
                self._bump_suppressed("SUPPRESS_MACRO_COOLDOWN")
                return None

            # 更新计数与锚点
            for evt in accepted:
                sec = str(evt.get("new_sector") or evt.get("sector") or "").strip()
                fs = _safe_float(evt.get("follow_strength"), 0.0)
                vb = _safe_float(evt.get("vwap_bias") or evt.get("avg_vwap_bias"), 0.0)
                self._sector_ebb_counts[sec] = self._sector_ebb_counts.get(sec, 0) + 1
                self._sector_ebb_last_fs[sec] = fs
                self._sector_ebb_last_vb[sec] = vb

            self._last_macro_ebb_ts = ts
            self._macro_ebb_daily_count += 1

            lead = min(accepted, key=lambda e: (_safe_float(e.get("follow_strength"), 50.0), _safe_float(e.get("vwap_bias") or e.get("avg_vwap_bias"), 0.0)))
            lead_sec = str(lead.get("new_sector") or lead.get("sector") or "主线板块")
            lead_code = _norm_code6(lead.get("lead_code") or lead.get("code") or "000001") or "000001"
            lead_fs = _safe_float(lead.get("follow_strength"), 0.0)
            all_vbs = [_safe_float(e.get("vwap_bias") or e.get("avg_vwap_bias"), 0.0) for e in accepted]
            avg_vb = sum(all_vbs) / len(all_vbs) if all_vbs else 0.0

            if len(accepted) == 1:
                kind = str(lead.get("kind") or "SECTOR_EBB")
                if kind == "GROUP_EBB_WARN":
                    names_cn = str(lead.get("names_cn") or lead.get("name") or "")
                    cnt = int(lead.get("count") or 2)
                    out = {
                        "kind": "GROUP_EBB_WARN",
                        "code": lead_code,
                        "name": f"群体退潮·{lead_sec}",
                        "sector": lead_sec,
                        "sectors": [lead_sec],
                        "codes": list(lead.get("codes") or ()),
                        "score": 95.0,
                        "win_rate": "群体退潮",
                        "reason": f"主线群体退潮警报，{lead_sec}等{cnt}只关注强股同步破均转弱，包括{names_cn}，平均距均{avg_vb:+.1f}%，注意高位锁盈防守",
                    }
                    self._record_recent_emit(
                        ts=ts, code=lead_code, name=out["name"], source="潮汐退潮预警",
                        decision_code="GROUP_EBB_WARN", direction="MACRO_EBB",
                        quality_score=95.0, day_pct=0.0, reason=out["reason"],
                    )
                    return out
                msg = str(lead.get("message") or "").strip()
                reason = msg if "主线退潮警报" in msg else f"主线退潮警报，{lead_sec}由强转弱降温退潮，强度{lead_fs:.0f}，距均{avg_vb:+.1f}%，注意高位锁盈防守"
                out = {
                    "kind": "SECTOR_EBB",
                    "code": lead_code,
                    "name": f"主线退潮·{lead_sec}",
                    "sector": lead_sec,
                    "sectors": [lead_sec],
                    "codes": [],
                    "score": 95.0,
                    "win_rate": "主线退潮",
                    "reason": reason,
                }
                self._record_recent_emit(
                    ts=ts, code=lead_code, name=out["name"], source="潮汐退潮预警",
                    decision_code="SECTOR_EBB", direction="MACRO_EBB",
                    quality_score=95.0, day_pct=0.0, reason=out["reason"],
                )
                return out

            sec_names = [str(e.get("new_sector") or e.get("sector") or "") for e in accepted]
            top3 = "、".join(sec_names[:3])
            all_codes: List[str] = []
            for e in accepted:
                for c in (e.get("codes") or ()):
                    cc = _norm_code6(c)
                    if cc:
                        all_codes.append(cc)
            out = {
                "kind": "MACRO_EBB_SUMMARY",
                "code": lead_code,
                "name": f"主线批量退潮·{lead_sec}等{len(accepted)}板块",
                "sector": lead_sec,
                "sectors": sec_names,
                "codes": all_codes,
                "score": 95.0,
                "win_rate": "批量退潮",
                "reason": (
                    f"主线批量退潮警报，{top3}等{len(accepted)}个板块同步转弱，"
                    f"最强降温{lead_sec}(强度{lead_fs:.0f})，平均距均{avg_vb:+.1f}%，注意高位锁盈防守"
                ),
            }
            self._record_recent_emit(
                ts=ts, code=lead_code, name=out["name"], source="潮汐退潮预警",
                decision_code="MACRO_EBB_SUMMARY", direction="MACRO_EBB",
                quality_score=95.0, day_pct=0.0, reason=out["reason"],
            )
            return out

    def _window_emit_counts_locked(self, now_ts: float) -> Tuple[int, int]:
        cutoff_60 = now_ts - 60.0
        cutoff_600 = now_ts - 600.0
        c60 = 0
        c600 = 0
        for t in self._emit_timestamps_non_p0:
            if t >= cutoff_600:
                c600 += 1
                if t >= cutoff_60:
                    c60 += 1
        return c60, c600

    def evaluate_adaptive_status(
        self,
        now_ts: Optional[float] = None,
        regime_snap: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """纯内存诊断当前播报节拍（偏严冷清 / 节拍健康 / 偏松偏吵）并给出安全护栏内建议。"""
        ts = float(now_ts if now_ts is not None else time.time())
        reg = regime_snap if regime_snap is not None else self._get_cached_regime_snapshot()
        with self._lock:
            reg_light = str((reg or {}).get("regime_light") or "YELLOW_SELECTIVE").upper()
            thr_key = _regime_threshold_key(reg_light)
            base_thr = float(DEFAULT_CONFIG[thr_key])
            active_thr = _safe_float(self._config.get(thr_key, base_thr), base_thr)
            lo_guard = max(42.0, base_thr - 10.0)
            hi_guard = min(82.0, base_thr + 10.0)

            win60, win600 = self._window_emit_counts_locked(ts)
            win60_max = int(self._config.get("window_60s_max", 12))
            target_min = int(self._config.get("adapt_target_per_10m_min", 2))
            target_max = int(self._config.get("adapt_target_per_10m_max", 12))

            near_threshold_count = sum(
                1
                for st in self._pool.values()
                if st.buy_broadcast_count == 0
                and (active_thr - 8.0) <= st.latest_quality < active_thr
            )
            suppressed_gate = int(self._daily_suppressed.get("HOLD_IN_POOL", 0)) + int(
                self._daily_suppressed.get("SUPPRESS_REGIME", 0)
            )
            suppressed_budget = int(self._daily_suppressed.get("SUPPRESS_BUDGET", 0))
            soft_budget = int(self._config.get("daily_soft_budget", 300))
            budget_exhausted = (soft_budget > 0 and self._daily_non_p0_emits >= soft_budget)
            reserved_cap = int(self._config.get("reserved_daily_cap", 100))
            chase_pen = _safe_float(self._config.get("red_chase_penalty", 8.0), 8.0)

            suggested: Dict[str, Any] = {}
            status = "BALANCED"
            label = "🟢节拍健康"
            reason = f"10分钟播报 {win600} 条 (目标 {target_min}~{target_max})，当前门槛 {active_thr:.1f} 分"

            if budget_exhausted:
                status = "BUDGET_EXHAUSTED"
                label = f"🔴日预算耗尽 {self._daily_non_p0_emits}/{soft_budget}"
                reason = (
                    f"普通日预算已满，已拦截节拍/预算 {suppressed_budget} 次；"
                    f"高分保底通道已放行 {self._daily_reserved_emits}/{reserved_cap}（请勿盲降门槛）"
                )
            elif win600 < target_min and suppressed_budget >= 3:
                status = "BUDGET_THROTTLED"
                label = "🟠节拍预算限流"
                reason = (
                    f"10分钟仅{win600}条，节拍预算拦截 {suppressed_budget} 次"
                    f"（日预算 {self._daily_non_p0_emits}/{soft_budget}，非门槛偏严）"
                )
            elif win600 < target_min and (suppressed_gate >= 3 or near_threshold_count >= 2):
                new_thr = round(max(lo_guard, active_thr - 3.0), 1)
                if new_thr < active_thr:
                    suggested[thr_key] = new_thr
                if reg_light == "RED_DEFENSE" and chase_pen > 4.0:
                    suggested["red_chase_penalty"] = round(max(4.0, chase_pen - 2.0), 1)
                if suggested:
                    status = "TOO_QUIET"
                    label = "🔵偏严冷清"
                    parts = [f"{thr_key}:{active_thr:.0f}->{suggested[thr_key]:.0f}"] if thr_key in suggested else []
                    if "red_chase_penalty" in suggested:
                        parts.append(f"追涨扣:{chase_pen:.0f}->{suggested['red_chase_penalty']:.0f}")
                    reason = (
                        f"10分钟仅{win600}条，拦门槛{suppressed_gate}次/贴近阈值{near_threshold_count}只，"
                        f"建议放宽({' / '.join(parts)})"
                    )
            elif win600 > target_max or win60 >= max(3, int(win60_max * 0.8)):
                new_thr = round(min(hi_guard, active_thr + 3.0), 1)
                if new_thr > active_thr:
                    suggested[thr_key] = new_thr
                if reg_light == "RED_DEFENSE" and chase_pen < 16.0:
                    suggested["red_chase_penalty"] = round(min(16.0, chase_pen + 2.0), 1)
                if suggested:
                    status = "TOO_NOISY"
                    label = "🟠偏松偏吵"
                    parts = [f"{thr_key}:{active_thr:.0f}->{suggested[thr_key]:.0f}"] if thr_key in suggested else []
                    if "red_chase_penalty" in suggested:
                        parts.append(f"追涨扣:{chase_pen:.0f}->{suggested['red_chase_penalty']:.0f}")
                    reason = (
                        f"10分钟达{win600}条(60s:{win60}/{win60_max})，"
                        f"建议收紧({' / '.join(parts)})"
                    )

            return {
                "status": status,
                "label": label,
                "reason": reason,
                "regime_light": reg_light,
                "threshold_key": thr_key,
                "active_threshold": round(active_thr, 1),
                "window_600s_count": win600,
                "window_60s_count": win60,
                "near_threshold_count": near_threshold_count,
                "suppressed_gate_count": suppressed_gate,
                "suppressed_budget_count": suppressed_budget,
                "budget_exhausted": budget_exhausted,
                "daily_non_p0_emits": self._daily_non_p0_emits,
                "daily_soft_budget": soft_budget,
                "reserved_emits": self._daily_reserved_emits,
                "reserved_daily_cap": reserved_cap,
                "suggested_updates": suggested,
                "last_adapt_desc": self._last_adapt_desc,
                "adapt_count": self._adapt_count,
                "auto_adapt_enabled": bool(self._config.get("auto_adapt_enabled", False)),
            }

    def maybe_auto_adapt(
        self,
        now_ts: Optional[float] = None,
        regime_snap: Optional[Dict[str, Any]] = None,
        *,
        force: bool = False,
        persist: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """按节拍状态在安全护栏内自动微调当前生态门槛（受最小冷却间隔与样本数保护）。"""
        ts = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            if not force:
                if not bool(self._config.get("auto_adapt_enabled", False)):
                    return None
                min_cd = float(self._config.get("adapt_min_interval_sec", 300.0))
                if self._last_adapt_ts > 0.0 and (ts - self._last_adapt_ts) < min_cd:
                    return None
                hhmmss = _hhmmss_int(ts)
                if 90000 <= hhmmss < 93500:
                    return None
                if len(self._pool) < 3:
                    return None
            diag = self.evaluate_adaptive_status(now_ts=ts, regime_snap=regime_snap)
            sug = dict(diag.get("suggested_updates") or {})
            if not sug:
                return None
            thr_key = str(diag["threshold_key"])
            old_thr = float(diag["active_threshold"])
            self._config.update(_sanitize_config_updates(sug))
            self._config_version += 1
            new_thr = _safe_float(self._config.get(thr_key, old_thr), old_thr)
            t_str = time.strftime("%H:%M:%S", time.localtime(ts))
            self._last_adapt_ts = ts
            self._adapt_count += 1
            self._last_adapt_desc = f"[{t_str}] {diag['label']} {thr_key}:{old_thr:.0f}->{new_thr:.0f} | {diag['reason']}"
            result = {
                "applied_updates": dict(sug),
                "desc": self._last_adapt_desc,
                "config": dict(self._config),
                "adaptive": dict(diag),
            }
        if persist:
            try:
                self.save_config()
            except Exception as exc:
                logger.warning("[ConvergenceHub] auto adapt save config failed: %s", exc)
        return result

    def nudge_active_regime(
        self,
        delta: float,
        *,
        regime_snap: Optional[Dict[str, Any]] = None,
        persist: bool = True,
    ) -> Dict[str, Any]:
        """一键快速手动微调当前生态灯门槛（及红灯追涨扣分）。"""
        reg = regime_snap if regime_snap is not None else self._get_cached_regime_snapshot()
        reg_light = str((reg or {}).get("regime_light") or "YELLOW_SELECTIVE").upper()
        thr_key = _regime_threshold_key(reg_light)
        with self._lock:
            old_thr = _safe_float(self._config.get(thr_key, DEFAULT_CONFIG[thr_key]), float(DEFAULT_CONFIG[thr_key]))
            new_thr = round(max(30.0, min(95.0, old_thr + float(delta))), 1)
            updates: Dict[str, Any] = {thr_key: new_thr}
            if reg_light == "RED_DEFENSE":
                old_pen = _safe_float(self._config.get("red_chase_penalty", 8.0), 8.0)
                pen_delta = -2.0 if delta < 0 else (2.0 if delta > 0 else 0.0)
                if pen_delta != 0.0:
                    updates["red_chase_penalty"] = round(max(0.0, min(40.0, old_pen + pen_delta)), 1)
            t_str = time.strftime("%H:%M:%S")
            self._config.update(_sanitize_config_updates(updates))
            self._config_version += 1
            self._last_adapt_desc = f"[{t_str}] 手动微调 {thr_key}:{old_thr:.0f}->{new_thr:.0f}"
            snap = dict(self._config)
        if persist:
            try:
                self.save_config()
            except Exception as exc:
                logger.warning("[ConvergenceHub] nudge save config failed: %s", exc)
        return snap

    def preview_pool_impact(
        self,
        candidate_config: Dict[str, Any],
        *,
        regime_snap: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """纯内存试算：基于当前池内个股分数估算新门槛可过线总数与新增可解锁未播股数。"""
        reg = regime_snap if regime_snap is not None else self._get_cached_regime_snapshot()
        with self._lock:
            merged = dict(self._config)
            merged.update(_sanitize_config_updates(candidate_config))
            cur_thr = _threshold_for_regime(reg, self._config)
            new_thr = _threshold_for_regime(reg, merged)
            cur_pass = 0
            new_pass = 0
            newly_unlocked = 0
            for st in self._pool.values():
                if st.latest_quality >= cur_thr:
                    cur_pass += 1
                if st.latest_quality >= new_thr:
                    new_pass += 1
                    if st.buy_broadcast_count == 0 and st.latest_quality < cur_thr:
                        newly_unlocked += 1
            return {
                "current_threshold": round(cur_thr, 1),
                "preview_threshold": round(new_thr, 1),
                "pool_size": len(self._pool),
                "current_pass_count": cur_pass,
                "preview_pass_count": new_pass,
                "newly_unlocked": newly_unlocked,
            }

    def get_pool_snapshot(self, limit: int = 120) -> Dict[str, Any]:
        """返回只读监控池快照与顶层汇总统计（供作战总台 Tab 渲染）。"""
        reg = self._get_cached_regime_snapshot()
        with self._lock:
            now_ts = time.time()
            expire_sec = float(self._config.get("candidate_expire_sec", 1800.0))
            candidates: List[tuple] = []
            saturated_count = 0
            for st in self._pool.values():
                if (
                    st.state == "CANDIDATE"
                    and st.buy_broadcast_count == 0
                    and st.risk_broadcast_count == 0
                    and (now_ts - st.last_seen_ts) > expire_sec
                ):
                    st.state = "EXPIRED"
                if st.state == "SATURATED":
                    saturated_count += 1
                candidates.append((
                    _STATE_SORT_PRIORITY.get(st.state, 9),
                    -round(st.latest_quality, 1),
                    -st.last_seen_ts,
                    st,
                ))
            candidates.sort(key=lambda t: (t[0], t[1], t[2]))
            top_n = max(1, int(limit))
            rows: List[Dict[str, Any]] = [
                {
                    "code": st.code,
                    "name": st.name or st.code,
                    "state": st.state,
                    "state_label": _STATE_CN.get(st.state, st.state),
                    "quality_score": round(st.latest_quality, 1),
                    "peak_quality": round(st.peak_quality, 1),
                    "sources": "+".join(sorted(st.distinct_sources))[:36],
                    "source_count": len(st.distinct_sources),
                    "hit_count": st.hit_count,
                    "day_pct": round(st.latest_pct, 2),
                    "vwap_bias_pct": round(st.latest_vwap_bias, 2),
                    "vol_ratio": round(st.latest_vol_ratio, 2),
                    "gradient": st.latest_gradient,
                    "sector": st.latest_sector,
                    "buy_broadcasts": st.buy_broadcast_count,
                    "risk_broadcasts": st.risk_broadcast_count,
                    "last_decision": st.last_decision,
                    "last_reason": st.last_reason,
                    "progression_tag": st.last_progression_tag,
                    "last_seen_ts": st.last_seen_ts,
                    "breakdown": dict(st.quality_breakdown),
                }
                for _, _, _, st in candidates[:top_n]
            ]
            soft_budget = int(self._config["daily_soft_budget"])
            win60, win600 = self._window_emit_counts_locked(now_ts)
            reg_light = str((reg or {}).get("regime_light") or "YELLOW_SELECTIVE").upper()
            active_thr = _threshold_for_regime(reg, self._config)
            total_emits = self._daily_non_p0_emits + self._daily_reserved_emits + self._daily_risk_emits + self._macro_ebb_daily_count
            summary = {
                "day": self._day or _day_str(now_ts),
                "pool_size": len(self._pool),
                "daily_soft_budget": soft_budget,
                "daily_non_p0_emits": self._daily_non_p0_emits,
                "reserved_emits": self._daily_reserved_emits,
                "reserved_daily_cap": int(self._config.get("reserved_daily_cap", 100)),
                "budget_remaining": max(0, soft_budget - self._daily_non_p0_emits),
                "first_emits": self._daily_first_emits,
                "progression_emits": self._daily_progression_emits,
                "risk_emits": self._daily_risk_emits,
                "macro_ebb_emits": self._macro_ebb_daily_count,
                "total_emits": total_emits,
                "window_60s_count": win60,
                "window_60s_max": int(self._config["window_60s_max"]),
                "window_600s_count": win600,
                "window_600s_max": int(self._config["window_600s_max"]),
                "regime_light": reg_light,
                "active_threshold": round(active_thr, 1),
                "config_version": self._config_version,
                "config_path": str(self._effective_config_path()),
                "saturated_count": saturated_count,
                "suppressed_total": int(sum(self._daily_suppressed.values())),
                "suppressed_by_code": dict(self._daily_suppressed),
            }
            adaptive = self.evaluate_adaptive_status(now_ts=now_ts, regime_snap=reg)
            return {
                "summary": summary,
                "config": dict(self._config),
                "adaptive": adaptive,
                "recent_emits": list(reversed(self._recent_emits))[:50],
                "rows": rows,
            }

    def export_daily_convergence_report(
        self,
        day: Optional[str] = None,
        root_dir: Optional[str | Path] = None,
    ) -> Dict[str, Any]:
        """盘后原子落盘收敛池快照（列式紧凑编码 + Zstd Level 6 极限压缩 + Top 50 Markdown）。"""
        from ats.fusion.shadow_compression import HAS_ZSTD, preferred_ext, write_bytes_compressed

        snap = self.get_pool_snapshot(limit=500)
        summary = snap["summary"]
        report_day = str(day or summary.get("day") or _day_str(time.time()))
        out_dir = _resolve_app_root(root_dir) / "logs" / "signal_tracking" / "reports"
        out_dir.mkdir(parents=True, exist_ok=True)
        ext = preferred_ext()
        archive_path = out_dir / f"convergence_pool_{report_day}.json{ext}"
        md_path = out_dir / f"convergence_pool_{report_day}.md"

        compact_rows = [
            [
                str(r.get("code") or ""),
                str(r.get("name") or ""),
                str(r.get("state") or ""),
                round(_safe_float(r.get("quality_score"), 0.0), 1),
                round(_safe_float(r.get("peak_quality"), 0.0), 1),
                str(r.get("sources") or ""),
                round(_safe_float(r.get("day_pct"), 0.0), 2),
                round(_safe_float(r.get("vwap_bias_pct"), 0.0), 2),
                round(_safe_float(r.get("vol_ratio"), 0.0), 2),
                int(r.get("gradient") or 0),
                int(r.get("buy_broadcasts") or 0),
                int(r.get("risk_broadcasts") or 0),
                str(r.get("last_decision") or ""),
                str(r.get("last_reason") or "")[:64],
            ]
            for r in snap["rows"]
        ]
        payload = {
            "schema_ver": 2,
            "report_day": report_day,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "summary": summary,
            "cols": _CONV_REPORT_COLS,
            "rows": compact_rows,
        }
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        compressed_bytes = write_bytes_compressed(
            str(archive_path),
            raw_bytes,
            use_zstd=True,
            level=6,
        )

        lines = [
            f"# 信号收敛池日报 ({report_day})",
            "",
            f"- 生成时间: {payload['generated_at']}",
            f"- 入池总数: {summary['pool_size']} | 非P0放行: {summary['daily_non_p0_emits']} / {summary['daily_soft_budget']}",
            f"- 首报: {summary['first_emits']} | 递进续报: {summary['progression_emits']} | 风控: {summary['risk_emits']} | 板块退潮摘要: {summary['macro_ebb_emits']}",
            f"- 已饱和静默: {summary['saturated_count']} | 拦截合计: {summary['suppressed_total']}",
            f"- 归档文件: `{archive_path.name}` ({compressed_bytes}B / raw {len(raw_bytes)}B)",
            "",
            "| 代码 | 名称 | 状态 | 质量分 | 共振源 | 涨幅% | 播报(买/风) | 最后说明 |",
            "| :--- | :--- | :--- | ---: | :--- | ---: | :---: | :--- |",
        ]
        for r in snap["rows"][:50]:
            lines.append(
                f"| {r['code']} | {r['name']} | {r['state_label']} | {r['quality_score']:.1f} | "
                f"{r['sources'] or '-'} | {r['day_pct']:+.2f}% | {r['buy_broadcasts']}/{r['risk_broadcasts']} | "
                f"{str(r['last_reason'] or '')[:40]} |"
            )
        tmp_md = md_path.with_suffix(".md.tmp")
        tmp_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp_md, md_path)

        return {
            "day": report_day,
            "archive_path": str(archive_path),
            "json_path": str(archive_path),
            "md_path": str(md_path),
            "raw_bytes": len(raw_bytes),
            "compressed_bytes": int(compressed_bytes),
            "codec": "zst" if HAS_ZSTD else "gz",
            "summary": summary,
        }
