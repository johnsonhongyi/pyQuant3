# -*- coding: utf-8 -*-
"""
ats/execution_follow/contracts.py
---------------------------------
实盘跟单多日 VWAP 分时策略框架强类型数据契约与安全工具函数。
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple


# ── 状态枚举常量 ─────────────────────────────────────────────────────────────
DAILY_ZONE_LOW_REVERSAL = "LOW_REVERSAL"
DAILY_ZONE_MID_TREND = "MID_TREND"
DAILY_ZONE_HIGH_EXHAUSTION = "HIGH_EXHAUSTION"
DAILY_ZONE_BEAR_PRESSURE = "BEAR_PRESSURE"
DAILY_ZONE_UNKNOWN = "UNKNOWN"

FRESH_LIVE_TDX = "LIVE_TDX"
FRESH_RAMDISK = "RAMDISK_CACHE"
FRESH_STALE = "STALE"
FRESH_MISSING = "MISSING"

PHASE_WATCHING = "WATCHING"
PHASE_T0_LOCKED = "T0_LOCKED"
PHASE_HOLDING = "HOLDING"
PHASE_REDUCED_1 = "REDUCED_1"
PHASE_EXIT_URGENT = "EXIT_URGENT"
PHASE_EXIT_URGENT_RESIDUAL = "EXIT_URGENT_RESIDUAL"
PHASE_CLOSED = "CLOSED"

ACT_WATCH = "WATCH"
ACT_BUY_SETUP = "BUY_SETUP"
ACT_BUY_TRIGGER = "BUY_TRIGGER"
ACT_HOLD = "HOLD"
ACT_WARN_TRIM = "WARN_TRIM"
ACT_REDUCE_33 = "REDUCE_33"
ACT_REDUCE_50 = "REDUCE_50"
ACT_EXIT_ALL = "EXIT_ALL"

URG_P0 = "P0_CRITICAL"
URG_P1 = "P1_ACTION"
URG_P2 = "P2_WATCH"
URG_P3 = "P3_INFO"


def norm_code6(raw: Any) -> str:
    """将任意格式股票代码规范为 6 位数字字符串。"""
    s = str(raw or "").strip().split(".")[0]
    low = s.lower()
    if len(low) >= 8 and low[:2] in ("sh", "sz", "bj") and low[2:].isdigit():
        return low[2:].zfill(6)
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return ""
    if len(digits) == 7 and digits[0] in ("0", "1", "2"):
        return digits[1:].zfill(6)
    if len(digits) > 6:
        digits = digits[-6:]
    return digits.zfill(6)


def is_wide_limit_board(code: str) -> bool:
    """创业板/科创板/北交所（20cm / 30cm 涨跌幅板块）。"""
    c6 = norm_code6(code)
    return c6.startswith(("300", "301", "688", "689", "920"))


def is_star_board(code: str) -> bool:
    """科创板（688/689，支持 200 股基数及 1 股递增规则）。"""
    c6 = norm_code6(code)
    return c6.startswith(("688", "689"))


def is_valid_stock_name(name: Any, code: str = "") -> bool:
    """判断股票名称是否为有效中文简称（过滤纯数字、空串、等于代码或占位符）。"""
    s = str(name or "").strip()
    if not s or s.isdigit() or s.startswith("标的_") or s in ("-", "--", "None", "nan"):
        return False
    c6 = norm_code6(code) if code else ""
    if c6 and s == c6:
        return False
    return True


def resolve_cn_stock_name(code: str, *candidates: Any) -> str:
    """按优先级解析股票中文简称，绝不被纯代码覆盖。"""
    c6 = norm_code6(code)
    for cand in candidates:
        if is_valid_stock_name(cand, c6):
            return str(cand).strip()
    if c6:
        try:
            from sys_utils import get_cached_stock_name, resolve_stock_name
            nm = get_cached_stock_name(c6)
            if is_valid_stock_name(nm, c6):
                return str(nm).strip()
            nm2 = resolve_stock_name(c6)
            if is_valid_stock_name(nm2, c6):
                return str(nm2).strip()
        except Exception:
            pass
    return c6


def safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else default
    except (TypeError, ValueError):
        return default


def round_sell_shares(code: str, available_shares: int, ratio: float) -> int:
    """
    按 A 股板块交易规则计算建议卖出股数。
    - 清仓（ratio >= 0.99）时返回全部可用股数（含零股一次性清零）；
    - 主板/创业板部分减仓按 100 股整数倍向下取整；
    - 科创板（688/689）部分减仓若 >= 200 则按 1 股精准取整（且若剩余 < 200 自动建议全清，防碎股挂单尴尬）；
    - 永远不会超过 available_shares。
    """
    avail = max(0, int(available_shares))
    if avail <= 0:
        return 0
    r = max(0.0, min(1.0, float(ratio)))
    if r <= 0.0:
        return 0
    if r >= 0.99:
        return avail

    raw = int(round(avail * r))
    if is_star_board(code):
        if avail <= 200:
            return avail
        qty = max(200, min(avail, raw))
        # 若卖完后剩余不足 200 股且非清仓比例过小，留着易变碎股，但仍尊重比例返回合法股数
        return qty

    if avail <= 100:
        return avail
    lot = (raw // 100) * 100
    if lot <= 0:
        lot = 100
    return min(avail, lot)


@dataclass
class DailyContext:
    """来自 tdd.get_tdx_Exp_day_to_df 的日线宏观定位与精确多日 (PV, Vol) 基线。"""
    code: str
    asof_date: str = ""
    daily_zone: str = DAILY_ZONE_UNKNOWN
    td_buy: int = 0
    td_sell: int = 0
    consecutive_up_days: int = 0
    ch_upper: float = 0.0
    ch_mid: float = 0.0
    ch_lower: float = 0.0
    ch_slope_deg: float = 0.0
    support_today: float = 0.0
    resist_today: float = 0.0
    reversal_line: float = 0.0
    ma5d: float = 0.0
    ma10d: float = 0.0
    ma20d: float = 0.0
    capital_shares: float = 0.0      # 流通股本（股）
    avg_vol_5d: float = 0.0          # 近5日均量（股）
    avg_turnover_5d: float = 0.0     # 近5日均换手率（%）
    daily_obv: float = 0.0
    daily_maobv: float = 0.0
    # 前 k-1 日静态累计成交额（元）与成交量（股）：key in {2, 4, 9, 19} 对应 3V/5V/10V/20V
    hist_pv_by_k: Dict[int, float] = field(default_factory=dict)
    hist_vol_by_k: Dict[int, float] = field(default_factory=dict)
    # 最近 25 个交易日 [(date_str, amount_yuan, vol_shares)] 供微缩图精确计算滚动 3V/5V/20V 曲线
    recent_days_pv_vol: List[Tuple[str, float, float]] = field(default_factory=list)
    # 严格因果的逐日日线定位快照（仅使用前一日及更早数据），key = 'YYYY-MM-DD'
    daily_positioning_by_date: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    prev_close: float = 0.0
    prev_high: float = 0.0
    prev_low: float = 0.0
    prev_vwap: float = 0.0
    is_full_enriched: bool = False
    is_valid: bool = False
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class IntradayBar:
    """单根 1 分钟（或采样分钟）分时柱。"""
    ts: float
    date: str
    hhmm: str
    open: float
    high: float
    low: float
    close: float
    volume: float          # 股
    amount: float = 0.0    # 元
    vwap: float = 0.0
    obv: float = 0.0
    maobv: float = 0.0


@dataclass
class MultiDayVWAPFeatures:
    """单只跟踪股当前时刻的因果多日 VWAP + 量/换手/OBV 实时特征快照。"""
    code: str
    name: str = ""
    trade_date: str = ""
    hhmm_int: int = 0
    freshness: str = FRESH_MISSING
    is_valid: bool = False
    price: float = 0.0
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    prev_close: float = 0.0
    day_pct: float = 0.0
    vw_today: float = 0.0
    vw_prev: float = 0.0
    v3: float = 0.0
    v5: float = 0.0
    v10: float = 0.0
    v20: float = 0.0
    vw_slope_5m: float = 0.0
    vw_slope_15m: float = 0.0
    v3_slope: float = 0.0
    v5_slope: float = 0.0
    vwap_bias_pct: float = 0.0
    v3_bias_pct: float = 0.0
    v5_bias_pct: float = 0.0
    band_spread_pct: float = 0.0
    is_bull_stack: bool = False
    is_bear_stack: bool = False
    minutes_above_vw: int = 0
    minutes_below_vw: int = 0
    vwap_reject_count: int = 0
    last_reject_price: float = 0.0
    last_reject_hhmm: str = ""
    lower_high_count: int = 0
    higher_low_confirmed: bool = False
    drawdown_from_day_high_pct: float = 0.0
    intraday_rebound_pct: float = 0.0
    intraday_close_pos: float = 0.5
    ma_spread_pct: float = 0.0
    ma20_slope_5d_pct: float = 0.0
    bias20_prev_pct: float = 0.0
    turnover_pct: float = 0.0
    virtual_turnover_ratio: float = 1.0
    volume_ratio: float = 1.0
    rebound_vol_ratio: float = 1.0
    obv_val: float = 0.0
    maobv_val: float = 0.0
    obv_slope_5m: float = 0.0
    obv_below_maobv: bool = False
    obv_top_divergence: bool = False
    reject_markers: List[Tuple[str, float, float]] = field(default_factory=list)  # (hhmm, price, vol_ratio)
    daily: Optional[DailyContext] = None
    data_note: str = ""

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "trade_date": self.trade_date,
            "hhmm_int": self.hhmm_int,
            "freshness": self.freshness,
            "is_valid": self.is_valid,
            "price": round(self.price, 3),
            "day_pct": round(self.day_pct, 2),
            "vw_today": round(self.vw_today, 3),
            "v3": round(self.v3, 3),
            "v5": round(self.v5, 3),
            "v10": round(self.v10, 3),
            "v20": round(self.v20, 3),
            "vwap_bias_pct": round(self.vwap_bias_pct, 2),
            "v3_bias_pct": round(self.v3_bias_pct, 2),
            "v5_bias_pct": round(self.v5_bias_pct, 2),
            "band_spread_pct": round(self.band_spread_pct, 2),
            "vw_slope_15m": round(self.vw_slope_15m, 3),
            "is_bull_stack": self.is_bull_stack,
            "is_bear_stack": self.is_bear_stack,
            "vwap_reject_count": self.vwap_reject_count,
            "lower_high_count": self.lower_high_count,
            "turnover_pct": round(self.turnover_pct, 2),
            "virtual_turnover_ratio": round(self.virtual_turnover_ratio, 2),
            "obv_below_maobv": self.obv_below_maobv,
            "obv_top_divergence": self.obv_top_divergence,
            "daily_zone": self.daily.daily_zone if self.daily else DAILY_ZONE_UNKNOWN,
            "td_sell": self.daily.td_sell if self.daily else 0,
            "td_buy": self.daily.td_buy if self.daily else 0,
        }


@dataclass
class FollowPositionState:
    """被跟单策略管理器持续迭代跟踪的单只持仓/观察仓状态。"""
    code: str
    name: str = ""
    strategy_id: str = "vwap_multiday_structure"
    cost_price: float = 0.0
    initial_shares: int = 0
    current_shares: int = 0
    sellable_shares: int = 0
    buy_date: str = ""
    days_held: int = 0
    phase: str = PHASE_WATCHING
    is_observer_lot: bool = False
    highest_price_since_entry: float = 0.0
    peak_pnl_pct: float = 0.0
    pending_action: str = ""
    pending_rule_id: str = ""
    pending_trigger_price: float = 0.0
    pending_trigger_ts: float = 0.0
    pending_target_shares: int = 0
    snooze_until_ts: float = 0.0
    last_alert_ts: float = 0.0
    unexecuted_alert_count: int = 0
    notes: str = ""
    ack_history: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FollowPositionState":
        valid_fields = cls.__dataclass_fields__.keys()
        kw = {k: v for k, v in data.items() if k in valid_fields}
        kw["code"] = norm_code6(kw.get("code", ""))
        return cls(**kw)


@dataclass
class StrategySignal:
    """策略输出的严格因果、可直接执行的机械化跟单指令。"""
    code: str
    strategy_id: str
    action: str
    urgency: str
    suggested_sell_ratio: float = 0.0
    suggested_shares: int = 0
    trigger_price: float = 0.0
    invalidation_price: float = 0.0
    target_price: float = 0.0
    rule_id: str = ""
    rule_tag: str = ""
    reason_cn: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0

    @property
    def is_sell_action(self) -> bool:
        return self.action in (ACT_REDUCE_33, ACT_REDUCE_50, ACT_EXIT_ALL)

    @property
    def is_buy_action(self) -> bool:
        return self.action in (ACT_BUY_TRIGGER, ACT_BUY_SETUP)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
