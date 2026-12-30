# -*- coding: utf-8 -*-
"""ats/fusion/hot_pool.py — 梯度热榜持续跟踪：口径、候选激活、最小席位判定与原子持久化。

严格遵守《梯度热榜持续跟踪：复审修订与执行方案》：
- 绝不修改既有内核等级、保底与交易执行（严禁修改 kernel.py、is_structure_prejudged 等）；
- 板块联动是入池证据，不是涨幅排名的别名；
- 双 10V 口径与前 9 日量价完整性校验硬门禁；
- 预登记试验参数（Provisional Config），标记 is_provisional = True；
- 四路候选输入（盘前日线种子、个股独立结构、盘中板块激活、跨日继承），一条盘中状态链；
- 单写者 HotPoolState，按 (trade_date, event_ts, code) 顺序推进，先更新全市场 SectorPulse，再评估个股；
- 四席位独立评分，三类时间戳（candidate_seeded/activated_ts, first_observed_ts, first_alert_ts）严格分离；
- 跨进程原子持久化（ats.persistence_lock）与 (day, code, transition, pulse_id) 幂等提示输出。
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import math
import os
import time
import copy
import tempfile
import threading
from collections import Counter
from functools import wraps
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from ats.fusion.sector import SectorMap, ThemeMap, get_sector_map, get_theme_map
from ats.fusion.structure_strength import build_structure_strength
from ats.snapshot_codec import SnapshotLock


def _pending_open_low_key(alert):
    if alert.get("transition") == "OPEN_LOW_VWAP_CONFIRMED" and alert.get("notification_delivered") is False:
        key = (alert.get("trade_date"), alert.get("code"), alert.get("seat"))
        if all(isinstance(item, str) for item in key):
            return key
    return None

def _app_root() -> str:
    from sys_utils import get_app_root
    return get_app_root()


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


def quote_is_fresh(q: Dict[str, Any], event_ts: float) -> bool:
    ts = _finite(q.get("ts") or q.get("timestamp"))
    px = _finite(q.get("price") or q.get("trade") or q.get("close"))
    pct = _finite(q.get("percent", q.get("pct")), float("nan"))
    day = q.get("trade_date")
    day_matches = not day or str(day) == time.strftime("%Y-%m-%d", time.localtime(event_ts))
    return day_matches and px > 0 and math.isfinite(pct) and ts > 0 and abs(event_ts - ts) <= 60.0


def _state_locked(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._state_lock:
            return method(self, *args, **kwargs)
    return locked


try:
    from ats.persistence_lock import directory_write_lock, replace_with_retry
    _HAS_PERSIST_LOCK = True
except Exception:
    _HAS_PERSIST_LOCK = False

logger = logging.getLogger(__name__)


# =====================================================================
# 1. 试验参数集 (Provisional & Calibrated Config)
# =====================================================================

TRANSITION_CN = {
    "FIRST_OBSERVED_BOTTOM": "底部潜伏观察",
    "FIRST_OBSERVED_TREND": "站上趋势观察",
    "PROMOTED_TO_TREND": "晋级趋势观察",
    "PROMOTED_TO_CORE_LEADER": "晋级核心领涨",
    "DEMOTED_TO_TREND": "回落趋势观察",
    "REARMED": "重新站回趋势",
    "LEADER_SWITCH": "领涨龙头更替",
    "EVICTED": "跌破失守淘汰",
    "SEAT_EVICTION": "席位淘汰出局",
    "OPEN_LOW_VWAP_CONFIRMED": "光脚均线主升确认",
}

REASON_CN_MAP = {
    "core_capacity_exceeded_demotion": "核心席位超额顺延降级",
    "trend_capacity_exceeded_demotion": "趋势席位超额末位淘汰",
    "trend_capacity_exceeded_eviction": "趋势席位超额末位淘汰",
    "bottom_capacity_exceeded_demotion": "底部席位超额末位淘汰",
    "bottom_capacity_exceeded_eviction": "底部席位超额末位淘汰",
    "bottom_break_and_pulse_decay": "跌破基座且板块退潮",
    "new_leader_outperformed": "新领头羊赛马分反超",
    "break_10v_and_momentum_weak": "失守10V且分时走弱",
    "max_drawdown_exceeded": "冲高回撤超阈值",
    "stale_timeout_evicted": "盘中失守超时淘汰",
    "10v_reclaim_with_healthy_turnover": "站稳10V且换手健康",
    "10v_structure_reclaim": "突破收复10V形态",
    "bottom_base_and_intraday_support": "筑底基座且分时承接",
    "reclaim_10v_and_vwap": "站回10V与均线",
    "lead_race_breakout": "赛马突破晋级领涨",
    "break_10v_and_vwap_support": "失守10V与均线支撑",
    "leader_alpha_decay": "龙头超额收益衰减",
    "leader_break_10v": "龙头失守10V破位",
    "rearmed_structure_reclaim": "重新站回趋势形态",
    "delayed_budget_consumed": "激活配额顺延入席",
    "bottom_support_break": "跌破底部基座支撑",
    "drawdown_eviction": "冲高回撤超阈值淘汰",
    "independent_structure": "个股量价结构独立确认",
    "open_low_vwap_confirmed": "开盘即最低且连续确认分时均线主升",
    "10v_structure_reclaim_open_low": "突破收复10V且开盘即最低均线主升",
    "independent_structure_open_low": "个股量价结构确认且开盘即最低均线主升",
    "bottom_base_and_intraday_support_open_low": "筑底基座承接且开盘即最低均线主升",
    "reclaim_10v_and_vwap_open_low": "站回10V与均线且开盘即最低主升",
    "lead_race_breakout_open_low": "赛马突破晋级领涨且开盘即最低均线主升",
}


def translate_reason_to_cn(reason: str) -> str:
    """将内部英文或带参数理由 100% 转译为自然流畅的专业中文，消除所有下划线和英文单词。"""
    if not reason:
        return "形态异动触发"
    r = str(reason).strip()
    if r in REASON_CN_MAP:
        return REASON_CN_MAP[r]

    if r.startswith("pulse_confirmed_"):
        sec = r.replace("pulse_confirmed_", "").replace("industry:", "").replace("theme:", "")
        return f"所属{sec}板块脉冲确认共振"
    if r.startswith("carried_from_"):
        from_seat = r.replace("carried_from_", "")
        from_seat_cn = TRANSITION_CN.get(from_seat, from_seat)
        return f"继承昨日{from_seat_cn}席位"
    if r.startswith("leader_surpassed_by_"):
        other_code = r.replace("leader_surpassed_by_", "")
        return f"领涨分被{other_code}反超"
    if r.startswith("leader_switch_from_"):
        parts = r.replace("leader_switch_from_", "").split("_to_")
        if len(parts) == 2:
            return f"领跑标的由{parts[0]}更替为{parts[1]}"
        return "领涨龙头更替"

    cn_clean = r.replace("_", " ")
    for k, v in REASON_CN_MAP.items():
        cn_clean = cn_clean.replace(k.replace("_", " "), v)
    return cn_clean


@dataclass
class HotPoolProvisionalConfig:
    """预登记可调整的初始试验参数集。

    标记 is_provisional = True，供 Step 1/Step 2 跑通验证，留待 Step 4 在校准集上网格优化。
    """
    is_provisional: bool = True

    # 板块脉冲时间窗与群起门禁
    pulse_window_sec: int = 180           # 同步脉冲时间窗（秒）
    min_pulse_active_count: int = 3       # 最少同步脉冲人数
    min_pulse_active_ratio: float = 0.15  # 最低有效成员异动占比 (active / valid)
    min_coverage_ratio: float = 0.50      # 最低行情覆盖率硬门禁 (valid / total_members)
    min_valid_members: int = 4            # 最小有效报价成员数（防止过小板块虚构群起）
    min_sector_alpha_pct: float = 0.35    # 板块相对市场中位数超额阈值 (%)
    min_member_delta_pct: float = 0.60    # 个体短窗增量涨幅阈值 (%)
    pulse_decay_timeout_sec: int = 300    # 脉冲衰减超时进入 EXPIRED 时间（秒）

    # 路径 1: 盘前日线水下止跌基座候选初筛阈值 (underwater_base_pool)
    premarket_seed_budget: int = 350      # 盘前种子名额上限（收敛至具备结构的 ~150–450 只）
    underwater_max_amp: float = 18.0      # 近 5/6 日最大振幅上限 (%)
    underwater_min_depth: float = -12.0   # 距 10V 下方最大深度 (%)
    underwater_max_depth: float = 2.0     # 距 10V 上方最大容差 (%)
    underwater_low_lift_pct: float = -1.5 # 昨低相对 10 日最低点下移容差 (%)，止跌企稳

    # 路径 2: 盘中板块激活与预算
    intraday_activation_budget: int = 100 # 单帧新增候选上限
    intraday_min_bias_vwap: float = 0.00  # 盘中相对分时 VWAP 容差 (%)，至少站稳分时 VWAP
    intraday_min_delta_pct: float = 0.50  # 盘中正向增量涨幅 (%)
    intraday_min_vol_ratio: float = 0.80  # 量比承接初筛

    # 10V 结构判定容差
    vwap10_tolerance_retest: float = 0.995 # 10V 回测承接容差
    vwap10_tolerance_break: float = 0.985  # 10V 失守下限容差

    # 席位容量上限 (Top-N) 与换血机制
    max_core_leaders: int = 15      # 核心领涨席容量上限 (Top 15)
    max_trend_watch: int = 60       # 10V 趋势观察席容量上限 (Top 60)
    max_bottom_watch: int = 60      # 底部潜伏观察席容量上限 (Top 60)
    global_intraday_budget: int = 150 # 当日累计首次盘中激活数，淘汰不返还
    structure_candidate_budget: int = 150 # 每帧按质量排序的新结构候选，已有履历不占发现配额
    seat_switch_margin: float = 0.0     # 默认按分竞争；正值仅用于隔离对照，未证明能改善覆盖
    max_tracking_reserve: int = 150     # 已真正发现但让出主榜的强结构候补，独立于排名容量

    # 开盘即最低 (Open≈Low) + 单日 VWAP 主升观察参数 (试验预登记)
    open_low_min_confirm_bars: int = 2
    open_low_min_confirm_gap_s: float = 30.0
    open_low_max_confirm_gap_s: float = 240.0
    open_low_max_pullback_pct: float = 2.0
    open_low_min_alert_pct: float = 1.5
    notify_seat_transitions: bool = True


# =====================================================================
# 2. 双 10V 质量核验与 SBC VWAP 源比对
# =====================================================================

@dataclass
class HotPoolCalibratedConfig(HotPoolProvisionalConfig):
    """兼容现有生产参数；效果验证状态以独立留出报告为准。"""
    is_provisional: bool = False
    premarket_seed_budget: int = 400
    max_core_leaders: int = 15
    max_trend_watch: int = 60
    max_bottom_watch: int = 60
    global_intraday_budget: int = 150
    notify_seat_transitions: bool = False


@dataclass
class Dual10VQuality:
    """双 10V 质量与有效性评估契约。"""
    static_10v: float = 0.0
    static_quality: str = "unavailable"  # "verified_amt_vol" | "tp_fallback" | "unavailable"
    dynamic_10v: Optional[float] = None
    dynamic_10v_usable: bool = False
    unusable_reason: str = ""
    obs_freshness: str = "unknown"
    vwap_timing_freshness: str = "unknown"
    prev9_keys_present: bool = False
    asof_date: str = ""
    evaluated_at: float = 0.0


def evaluate_10v_quality(
    daily_ctx: Dict[str, Any],
    obs_evidence: Optional[Dict[str, Any]],
    trade_date: str,
    today_vwap: float = 0.0,
    today_volume: float = 0.0,
    evaluated_at: float = 0.0,
) -> Dual10VQuality:
    """显式核验静态 10V（截至昨日日线）与动态 10V（含今日实时累计量价）。

    硬门禁：若缺少有效成交额/成交量、前 9 日量价键缺失或非当日 same_day 新鲜特征，
    dynamic_10v_usable 必须为 False，严禁把 including_current["10"] 用于趋势判定！
    """
    now_ts = evaluated_at if evaluated_at > 0 else time.time()
    res = Dual10VQuality(asof_date=trade_date, evaluated_at=now_ts)

    daily = daily_ctx or {}
    v10 = _finite(daily.get("vwap10"))
    res.static_10v = v10

    # 检查前 9 日量价键
    v9_val = daily.get("vwap_prev9_value")
    v9_vol = daily.get("vwap_prev9_volume")
    has_prev9 = (_finite(v9_val) > 0 and _finite(v9_vol) > 0)
    res.prev9_keys_present = has_prev9

    if v10 <= 0.0:
        res.static_quality = "unavailable"
    elif has_prev9:
        res.static_quality = "verified_amt_vol"
    else:
        # context.py:236 校验失败时这两个键直接缺失，此时静态 vwap10 含有典型价 tp 回退
        res.static_quality = "tp_fallback"

    # 评估动态 10V (含今日累计)
    if not isinstance(obs_evidence, dict):
        res.dynamic_10v_usable = False
        res.unusable_reason = "missing_obs_evidence"
        return res

    obs_fresh = str(obs_evidence.get("freshness") or "unknown")
    res.obs_freshness = obs_fresh

    vwap_raw = obs_evidence.get("vwap")
    vwap_dict = vwap_raw if isinstance(vwap_raw, dict) else {}
    timing_raw = vwap_dict.get("timing")
    timing_dict = timing_raw if isinstance(timing_raw, dict) else {}
    timing_fresh = str(timing_dict.get("freshness") or "unknown")
    res.vwap_timing_freshness = timing_fresh

    incl_raw = vwap_dict.get("including_current")
    incl = incl_raw if isinstance(incl_raw, dict) else {}
    dyn_10 = incl.get("10")
    if dyn_10 is not None:
        try:
            value = _finite(dyn_10, float("nan"))
            res.dynamic_10v = value if math.isfinite(value) else None
        except (ValueError, TypeError):
            res.dynamic_10v = None

    # 硬性门禁核验
    if obs_evidence.get("trade_date", trade_date) != trade_date:
        res.unusable_reason = "obs_trade_date_mismatch"
    elif obs_fresh != "same_day":
        res.dynamic_10v_usable = False
        res.unusable_reason = f"obs_freshness_not_same_day({obs_fresh})"
    elif timing_fresh != "same_day":
        res.dynamic_10v_usable = False
        res.unusable_reason = f"vwap_timing_not_same_day({timing_fresh})"
    elif not has_prev9:
        res.dynamic_10v_usable = False
        res.unusable_reason = "missing_prev9_value_volume_keys"
    elif _finite(today_vwap) > 0.0 and _finite(today_volume) > 0.0:
        val_total = float(v9_val) + today_vwap * today_volume
        vol_total = float(v9_vol) + today_volume
        calc_dyn10 = val_total / vol_total if vol_total > 0 else 0.0
        res.dynamic_10v = round(calc_dyn10, 4)
        res.dynamic_10v_usable = (math.isfinite(res.dynamic_10v) and res.dynamic_10v > 0.0)
        if not res.dynamic_10v_usable:
            res.unusable_reason = "calc_dynamic_10v_non_positive"
    else:
        res.dynamic_10v_usable = False
        res.unusable_reason = "missing_valid_today_vwap_or_volume"

    return res


def compare_sbc_vwap_source(
    period_mode: str,
    df_view_vwap: float,
    dynamic_10v: Optional[float],
    source: str,
    ts: float,
    volume_unit: str = "shares",
) -> Dict[str, Any]:
    """SBC 分时金色均价线与观察层动态 10V 的核源记录。

    显式记录图表显示周期（1m/3d/5d/10d）、输入来源、时间戳和成交量单位。
    """
    diff = None
    diff_pct = None
    if dynamic_10v is not None and dynamic_10v > 0 and df_view_vwap > 0:
        diff = round(df_view_vwap - dynamic_10v, 4)
        diff_pct = round((df_view_vwap / dynamic_10v - 1.0) * 100.0, 3)

    return {
        "period_mode": period_mode,
        "df_view_vwap": df_view_vwap,
        "dynamic_10v": dynamic_10v,
        "source": source,
        "ts": ts,
        "volume_unit": volume_unit,
        "diff": diff,
        "diff_pct": diff_pct,
        "is_same_concept": (period_mode == "10d" and diff_pct is not None and abs(diff_pct) < 1.0),
        "note": "SBC多日分时累计cumsum vs Fusion前9日加权累计，需在10d模式与相同单位下方可直接比对",
    }


# =====================================================================
# 3. 行业与多概念双轨板块脉冲引擎 (SectorPulseEngine)
# =====================================================================

@dataclass
class SectorPulse:
    """单个板块在特定时窗内的脉冲状态。"""
    sector_key: str                     # "industry:计算机-IT服务" 或 "theme:人形机器人"
    sector_type: str                    # "industry" | "theme"
    sector_name: str                    # 纯净板块名称
    first_pulse_ts: float = 0.0         # 首次群起时间戳
    last_pulse_ts: float = 0.0          # 最新脉冲时间戳
    total_member_count: int = 0         # 全市场该板块总成员数分母
    valid_count: int = 0                # 当日新鲜有效报价成员数
    active_count: int = 0               # 同窗正向增量异动成员数
    coverage_ratio: float = 0.0         # valid_count / max(1, total_member_count)
    active_ratio: float = 0.0           # active_count / max(1, valid_count)
    active_members: List[Dict[str, Any]] = field(default_factory=list) # [{code, start_ts, delta_pct, vol_ratio}]
    sector_alpha_pct: float = 0.0       # 板块相对市场超额 (%)
    sustained_bars: int = 0             # 持续根数
    max_drawback_pct: float = 0.0       # 最大回撤 (%)
    re_pulse_count: int = 0             # 二次脉冲次数
    state: str = "IDLE"                 # IDLE | NEW_IMPULSE | SUSTAINED | DECAY_WATCH | EXPIRED | REACTIVATED
    peak_pct: float = 0.0               # 脉冲峰值涨幅
    source: str = "live_snapshot"
    asof_ts: float = 0.0
    trade_date: str = ""
    freshness: str = "same_day"

    @property
    def is_confirmed(self) -> bool:
        """是否处于已确认的群起共振状态。"""
        return self.freshness == "same_day" and self.state in ("NEW_IMPULSE", "SUSTAINED", "REACTIVATED")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> SectorPulse:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


class SectorPulseEngine:
    """双轨板块脉冲引擎：全量维护二级行业与多概念板块的群起、持续、衰减与再激活。

    严禁 split(";", 1)[0] 单标签截断，严禁静默合并名称相近板块。
    具有硬性最低行情覆盖率门禁 (min_coverage_ratio) 与状态滞回。
    """

    def __init__(
        self,
        config: Optional[HotPoolProvisionalConfig] = None,
        sector_map: Optional[SectorMap] = None,
        theme_map: Optional[ThemeMap] = None,
    ):
        self.config = config or HotPoolProvisionalConfig()
        self.sector_map = sector_map or get_sector_map()
        self.theme_map = theme_map or get_theme_map()

        self.pulses: Dict[str, SectorPulse] = {}
        # 记录个股历史价格窗口: code -> [(ts, price, pct)] 用于计算短窗增量
        self._price_windows: Dict[str, List[Tuple[float, float, float]]] = {}
        # 缓存全市场各板块固定成员列表: sector_key -> set[code]
        self._sector_members_cache: Dict[str, Set[str]] = {}
        self._cache_initialized = False

    def init_membership(self, all_codes: Iterable[str]) -> None:
        """显式初始化全市场成员与各行业/概念的从属映射（建立权威全市场固定分母）。"""
        self._sector_members_cache.clear()
        broad_concepts = getattr(ThemeMap, "BROAD", set())

        # 保证成员分母为全市场固定权威分母，不因首帧行情残缺而缩水
        cand_codes = set(all_codes)
        cand_codes.update(getattr(self.sector_map, "code2sector", {}))
        cand_codes.update(getattr(self.theme_map, "code2tags", {}))
        if self.sector_map and hasattr(self.sector_map, "keys"):
            cand_codes.update(self.sector_map.keys())
        if self.theme_map and hasattr(self.theme_map, "keys"):
            cand_codes.update(self.theme_map.keys())

        for raw_code in sorted(cand_codes, key=str):
            code = str(raw_code).zfill(6)
            # 1. 二级行业
            sec = self.sector_map.get(code) if self.sector_map else "未分类"
            if sec and sec != "未分类":
                k_ind = f"industry:{sec}"
                self._sector_members_cache.setdefault(k_ind, set()).add(code)

            # 2. 多概念 (复用 ThemeMap.BROAD 过滤)
            if self.theme_map:
                tags = self.theme_map.get(code)
                for t in tags:
                    t_str = str(t).strip()
                    if t_str and t_str not in broad_concepts and t_str not in ("0", "--", "nan", "None"):
                        k_thm = f"theme:{t_str}"
                        self._sector_members_cache.setdefault(k_thm, set()).add(code)

        self._cache_initialized = True
        self._membership_codes = {str(c).zfill(6) for c in cand_codes}

    def _init_sector_membership(self, all_codes: Iterable[str]) -> None:
        """懒加载初始化全市场成员与各行业/概念的从属映射。"""
        codes = set(all_codes)
        if self._cache_initialized and codes.issubset(getattr(self, "_membership_codes", set())):
            return
        self.init_membership(codes | getattr(self, "_membership_codes", set()))

    def get_stock_sectors(self, code: str) -> List[Tuple[str, str, str]]:
        """获取单个股票的所有所属板块: List[(sector_key, sector_type, sector_name)]。"""
        code = str(code).zfill(6)
        out = []
        sec = self.sector_map.get(code) if self.sector_map else "未分类"
        if sec and sec != "未分类":
            out.append((f"industry:{sec}", "industry", sec))

        if self.theme_map:
            broad_concepts = getattr(ThemeMap, "BROAD", set())
            for t in self.theme_map.get(code):
                t_str = str(t).strip()
                if t_str and t_str not in broad_concepts and t_str not in ("0", "--", "nan", "None"):
                    out.append((f"theme:{t_str}", "theme", t_str))
        return out

    def step_frame(
        self,
        trade_date: str,
        event_ts: float,
        quotes_map: Dict[str, Dict[str, Any]],
        market_pct: float = 0.0,
        source: str = "live_snapshot",
    ) -> Dict[str, SectorPulse]:
        """原子批处理：在同一 (trade_date, event_ts) 切片更新全市场 SectorPulse。

        quotes_map: {code: {"price": float, "percent": float, "volume": float, "vwap": float, ...}}
        """
        self._init_sector_membership(quotes_map.keys())
        w_sec = self.config.pulse_window_sec

        # 1. 更新各股滚动窗口，计算短窗增量 delta_pct
        deltas: Dict[str, float] = {}
        for code, q in quotes_map.items():
            px = _finite(q.get("price") or q.get("trade") or q.get("close"))
            pct = _finite(q.get("percent", q.get("pct")))
            if px <= 0.0:
                continue
            # 价格窗口更新前必须先执行逐股时间戳新鲜度校验，过期陈旧数据绝不进入价格窗口
            q_ts = _finite(q.get("ts") or q.get("timestamp"))
            if not quote_is_fresh(q, event_ts):
                continue
            hist = self._price_windows.setdefault(code, [])
            if not hist or q_ts > hist[-1][0]:
                hist.append((q_ts, px, pct))
            # 修剪超出窗口的历史
            cutoff = event_ts - w_sec
            while len(hist) > 1 and hist[0][0] < cutoff:
                hist.pop(0)

            # 计算增量涨幅
            base_pct = hist[0][2]
            delta = pct - base_pct
            deltas[code] = delta

        # 2. 依次评估各板块脉冲
        for sector_key, members in self._sector_members_cache.items():
            tot_count = len(members)
            if tot_count < self.config.min_valid_members:
                continue

            sec_type, sec_name = sector_key.split(":", 1)
            pulse = self.pulses.get(sector_key)
            if pulse is None:
                pulse = SectorPulse(
                    sector_key=sector_key,
                    sector_type=sec_type,
                    sector_name=sec_name,
                    total_member_count=tot_count,
                    trade_date=trade_date,
                    source=source,
                )
                self.pulses[sector_key] = pulse

            pulse.total_member_count = tot_count
            pulse.asof_ts = event_ts
            pulse.trade_date = trade_date

            # 统计当日有效报价成员数与短窗异动成员
            valid_members = []
            active_list = []
            valid_pct_sum = 0.0

            for c in members:
                q = quotes_map.get(c)
                if not q:
                    continue
                px = _finite(q.get("price") or q.get("trade") or q.get("close"))
                if px <= 0.0:
                    continue
                # 逐股行情新鲜度门禁：过滤陈旧或跨日延迟数据，防止虚假抬高覆盖率
                q_ts = _finite(q.get("ts") or q.get("timestamp"))
                if not quote_is_fresh(q, event_ts):
                    continue
                pct = _finite(q.get("percent", q.get("pct")))
                valid_members.append(c)
                valid_pct_sum += pct

                # 检查个体增量涨幅与量比承接
                d_pct = deltas.get(c, 0.0)
                vol_r = float(q.get("ratio") or q.get("vol_ratio") or 1.0)
                if d_pct >= self.config.min_member_delta_pct:
                    active_list.append({
                        "code": c,
                        "start_ts": event_ts,
                        "delta_pct": round(d_pct, 2),
                        "pct": round(pct, 2),
                        "vol_ratio": round(vol_r, 2),
                    })

            n_valid = len(valid_members)
            pulse.valid_count = n_valid
            cov_ratio = n_valid / max(1, tot_count)
            pulse.coverage_ratio = round(cov_ratio, 3)

            n_active = len(active_list)
            pulse.active_count = n_active
            act_ratio = n_active / max(1, n_valid) if n_valid > 0 else 0.0
            pulse.active_ratio = round(act_ratio, 3)
            pulse.active_members = active_list

            sec_avg_pct = (valid_pct_sum / n_valid) if n_valid > 0 else 0.0
            market_available = market_pct is not None and math.isfinite(market_pct)
            sec_alpha = sec_avg_pct - market_pct if market_available else 0.0
            pulse.sector_alpha_pct = round(sec_alpha, 2)

            # 状态滞回与硬门禁
            # 硬门禁：覆盖率必须 >= min_coverage_ratio 且 n_valid >= min_valid_members
            is_coverage_ok = (cov_ratio >= self.config.min_coverage_ratio and n_valid >= self.config.min_valid_members)
            pulse.freshness = "same_day" if market_available and is_coverage_ok else "unavailable"
            if pulse.freshness != "same_day":
                continue  # 数据缺失不能解释为板块退潮。

            # 群起条件
            is_impulse_trigger = (
                is_coverage_ok
                and market_available
                and n_active >= self.config.min_pulse_active_count
                and act_ratio >= self.config.min_pulse_active_ratio
                and sec_alpha >= self.config.min_sector_alpha_pct
            )

            if is_impulse_trigger:
                pulse.last_pulse_ts = event_ts
                if sec_avg_pct > pulse.peak_pct:
                    pulse.peak_pct = sec_avg_pct

                if pulse.state in ("IDLE", "EXPIRED"):
                    if pulse.first_pulse_ts > 0.0:
                        # 曾发生过群起，属于二次群起
                        pulse.state = "REACTIVATED"
                        pulse.re_pulse_count += 1
                    else:
                        pulse.state = "NEW_IMPULSE"
                        pulse.first_pulse_ts = event_ts
                    pulse.sustained_bars = 1
                    pulse.max_drawback_pct = 0.0
                elif pulse.state == "DECAY_WATCH":
                    pulse.state = "REACTIVATED"
                    pulse.re_pulse_count += 1
                    pulse.sustained_bars += 1
                elif pulse.state in ("NEW_IMPULSE", "SUSTAINED", "REACTIVATED"):
                    pulse.state = "SUSTAINED"
                    pulse.sustained_bars += 1
            else:
                # 未达群起标准时的衰减与失效处理
                if pulse.state in ("NEW_IMPULSE", "SUSTAINED", "REACTIVATED"):
                    pulse.state = "DECAY_WATCH"
                    if pulse.peak_pct > 0.0 and sec_avg_pct < pulse.peak_pct:
                        drawback = pulse.peak_pct - sec_avg_pct
                        if drawback > pulse.max_drawback_pct:
                            pulse.max_drawback_pct = round(drawback, 2)
                elif pulse.state == "DECAY_WATCH":
                    # 检查是否衰减超时
                    elapsed = event_ts - pulse.last_pulse_ts
                    if elapsed > self.config.pulse_decay_timeout_sec:
                        pulse.state = "EXPIRED"

        return self.pulses


# =====================================================================
# 4. 三路候选激活数据契约 (CandidateActivation)
# =====================================================================

@dataclass
class CandidateActivation:
    """三路候选激活统一数据契约。"""
    code: str
    trade_date: str
    ts: float
    source: str          # "premarket_seed" | "intraday_sector_pulse" | "cross_day_carry"
    reason: str
    sector: str
    evidence_ids: Dict[str, Any] = field(default_factory=dict)
    candidate_seeded_ts: float = 0.0     # 盘前装入待扫候选池时间（不计入早发现）
    candidate_activated_ts: float = 0.0  # 盘中激活入池时间

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> CandidateActivation:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


# =====================================================================
# 5. 内存级最小席位判定状态机 (HotPoolState)
# =====================================================================

@dataclass
class StockSeatState:
    """个股在热榜席位中的完整跟踪状态。"""
    code: str
    trade_date: str
    seat: str = "NONE"                  # "BOTTOM_WATCH" | "TREND_WATCH" | "CORE_LEADER" | "EVICTED" | "NONE"
    sector_confirm_state: str = "PENDING_SECTOR" # "PENDING_SECTOR" | "SECTOR_CONFIRMED"
    primary_sector: str = ""

    # 三类关键时间戳严格分离
    candidate_seeded_ts: float = 0.0     # 盘前种子时间（不计入早发现）
    candidate_activated_ts: float = 0.0  # 盘中激活时间（不计入早发现）
    first_observed_ts: float = 0.0       # 盘中首次满足席位准入的时间（早发现历史留存）
    first_observed_ts_today: float = 0.0 # 当日首次观察入席时间（严格用于当日早涨与领先时差，杜绝跨日污染）
    first_alert_ts: float = 0.0          # 首次触发状态转移提示的时间

    # 轨迹与时限记录
    first_10v_reclaim_ts: float = 0.0    # 首次站上/收复 10V 时间
    seat_enter_ts: float = 0.0           # 进入当前席位的时间
    promoted_ts: float = 0.0             # 晋级时间
    last_valid_ts: float = 0.0           # 最新有效更新时间
    peak_price: float = 0.0              # 观察期最高价
    max_drawdown_pct: float = 0.0        # 观察期最大回撤
    sustained_bars: int = 0              # 席位维持根数

    # 淘汰与恢复履历
    from_seat: str = ""                  # 淘汰前所在席位
    evicted_ts: float = 0.0              # 淘汰时间
    eviction_reason: str = ""            # 淘汰原因
    eviction_price: float = 0.0          # 淘汰时价格
    eviction_count: int = 0              # 累计淘汰次数

    # 评分与实时量价缓存
    price: float = 0.0                   # 实时现价
    pct: float = 0.0                     # 实时涨幅%
    watch_score: float = 0.0
    alpha_vs_sector: float = 0.0
    is_above_10v: bool = False           # 当前是否处于 10V 线上 (反映当前实时状态)
    ref_10v: float = 0.0                 # 判定所参考的 10V 价格基准
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> StockSeatState:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


class HotPoolState:
    """单写者最小席位判定状态机。

    严格按 (trade_date, event_ts, code) 顺序推进！
    先更新全市场 SectorPulse，再评估候选池内各股。
    """

    def __init__(
        self,
        config: Optional[HotPoolProvisionalConfig] = None,
        sector_engine: Optional[SectorPulseEngine] = None,
    ):
        # 保留现有生产参数；配置名称和标志不代表已取得留出实证。
        self._state_lock = SnapshotLock()
        self.config = config or HotPoolCalibratedConfig()
        self.sector_engine = sector_engine or SectorPulseEngine(config=self.config)

        # 候选池: code -> CandidateActivation
        self.candidates: Dict[str, CandidateActivation] = {}
        # 个股席位状态: code -> StockSeatState
        self.seats: Dict[str, StockSeatState] = {}
        # 淘汰归档记录: code -> List[Dict[str, Any]]
        self.evicted_history: Dict[str, List[Dict[str, Any]]] = {}

        # 审计与去重事件提示
        self.late_frame_audit_log: List[Dict[str, Any]] = []
        self.events_log: List[Dict[str, Any]] = []
        self.alerts_log: List[Dict[str, Any]] = []
        self._emitted_alert_keys: Set[Tuple[str, str, str, str]] = set() # (day, code, transition, pulse_id)
        self._uncertain_callback_keys: Set[Tuple[str, str, str, str]] = set()

        # 板块第一龙头跟踪 (sector -> code)
        self.prime_leader_by_sector: Dict[str, str] = {}

        self.last_valid_ts: float = 0.0
        self.current_trade_date: str = ""

        # 全局盘中激活预算控制与延时消费队列
        self.intraday_activated_count: int = 0
        self.budget_delayed_queue: List[str] = []
        self.budget_delayed_count: int = 0
        self.budget_delay_ms: float = 0.0

        # 统一系统报警回调机制 (与主系统 instock_MonitorTK._safe_on_voice_alert 对齐)
        self.alert_callback: Optional[Callable[[str, str, str], None]] = None
        self.notifications_enabled = True
        self.market_evidence: Dict[str, Any] = {}
        self.frame_diagnostics: Dict[str, Any] = {}
        self.observation_history: Dict[str, List[Dict[str, Any]]] = {}
        self.history_diagnostics: Dict[str, Any] = {}
        self.quote_volume_windows: Dict[str, Any] = {}
        self.local_turnover_state: Dict[str, Any] = {}
        self.quote_volume_references: Dict[str, Any] = {}
        self.premarket_seed_completed = False
        self._intraday_activated_codes: Set[str] = set()
        self._recovery_warmup_until = 0.0
        self._recovery_needs_warmup = False
        self._frame_alerts = None
        # 信号降噪与防抖状态（不影响 alerts_log / events_log 审计留痕）
        self._alert_deliver_cooldown_ts: Dict[Tuple[str, str], float] = {}
        self._rearm_deliver_count_by_code: Dict[str, int] = {}
        self._noisy_alert_trade_date: str = ""

    # -----------------------------------------------------------------
    # 路径 1: 盘前日线种子 (premarket_seed) — 精确收敛至 ~150–450 只
    # -----------------------------------------------------------------
    @_state_locked
    def record_gradient_observation(self, code, day, ts, tier, rar, patterns):
        """复用既有融合信号作为观察证据；不能替代当前结构与报价准入门禁。"""
        if day != self.current_trade_date or tier < 2:
            return
        rows = self.observation_history.setdefault(code, [])
        row = next((r for r in rows if r["trade_date"] == day), None)
        if row is None:
            row = dict(trade_date=day, first_ts=ts, last_ts=ts,
                       source="live_gradient", first_qualified_ts=0.0,
                       supported_bars=0, peak_score=0.0, changes=[])
            rows.append(row)
            del rows[:-10]
        signal = row.setdefault("signals", {}).setdefault("gradient", dict(first_ts=ts))
        if ts >= signal.get("last_ts", 0):
            signal.update(last_ts=ts, evidence=dict(tier=tier, rar=rar, patterns=list(patterns)))
        if code not in self.candidates:
            sectors = self.sector_engine.get_stock_sectors(code)
            sector = sectors[0][0] if sectors else "industry:未分类"
            self.candidates[code] = CandidateActivation(code, day, ts, "fused_signal",
                "independent_structure", sector,
                evidence_ids={"awaiting_structure_activation": True}, candidate_seeded_ts=ts)

    @_state_locked
    def merge_observation_history(self, history, trade_date, asof_ts, diagnostics=None):
        """合并后台历史；仅恢复观察身份，不回填实盘首次发现或放行今日席位。"""
        from ats.fusion.hot_pool_history import merge_day
        for code, rows in history.items():
            by_day = {row["trade_date"]: copy.deepcopy(row) for row in rows
                      if row.get("last_ts", 0) <= asof_ts and row["trade_date"] <= trade_date}
            for row in self.observation_history.get(code, []):
                old = by_day.get(row["trade_date"])
                by_day[row["trade_date"]] = merge_day(old, row) if old else copy.deepcopy(row)
            ordered = sorted(by_day.values(), key=lambda row: row["trade_date"])[-10:]
            if not ordered:
                continue
            self.observation_history[code] = ordered
            latest = ordered[-1]
            if code in self.seats or not (latest.get("qualified") or latest.get("signals")):
                continue
            sectors = self.sector_engine.get_stock_sectors(code)
            sector = sectors[0][0] if sectors else "industry:未分类"
            if code not in self.candidates:
                self.candidates[code] = CandidateActivation(code, trade_date, asof_ts,
                    "historical_strength", "independent_structure", sector,
                    evidence_ids={"history_first_ts": ordered[0]["first_ts"], "awaiting_structure_activation": True},
                    candidate_seeded_ts=asof_ts)
            self.seats[code] = StockSeatState(code=code, trade_date=trade_date, seat="NONE",
                primary_sector=sector, evidence=dict(freshness="awaiting_quote",
                source="historical_strength", trade_date=trade_date, historical_observation=True))
        self.history_diagnostics = copy.deepcopy(diagnostics or self.history_diagnostics)
        if trade_date:
            self.compact_cold_history(current_trade_date=trade_date)

    @_state_locked
    def compact_cold_history(
        self,
        current_trade_date: Optional[str] = None,
        keep_none_days: int = 5,
    ) -> int:
        """Compact already-closed observation_history days to cut Python dict/Arena heap."""
        from ats.fusion.hot_pool_history import compact_closed_day_row

        cur_day = str(current_trade_date or self.current_trade_date or "")[:10]
        if not cur_day or not self.observation_history:
            return 0
        active_codes = set(self.seats.keys()) | set(self.candidates.keys())
        compacted = 0
        for code in list(self.observation_history.keys()):
            rows = self.observation_history.get(code)
            if not rows:
                continue
            new_rows = []
            for r in rows:
                if isinstance(r, dict) and str(r.get("trade_date") or "")[:10] < cur_day:
                    nr = compact_closed_day_row(r)
                    if len(nr) != len(r) or nr.get("strength") != r.get("strength"):
                        compacted += 1
                    new_rows.append(nr)
                else:
                    new_rows.append(r)
            if code not in active_codes and len(new_rows) > keep_none_days:
                all_inert = all(
                    isinstance(r, dict)
                    and str(r.get("stage") or "NONE") == "NONE"
                    and not r.get("qualified")
                    and not r.get("listed")
                    and not r.get("seat")
                    and not r.get("open_low_intraday_confirmed")
                    for r in new_rows
                )
                if all_inert:
                    new_rows = new_rows[-keep_none_days:]
            self.observation_history[code] = new_rows
        if compacted > 0 or not hasattr(self.observation_history, "frozen_row_bytes"):
            try:
                from ats.fusion.hot_pool_history_store import CompactObservationHistory
                self.observation_history = CompactObservationHistory.from_dict(
                    self.observation_history, cur_day
                )
            except Exception as _e_coh:
                logger.debug("CompactObservationHistory build skipped: %s", _e_coh)
        return compacted

    @_state_locked
    def seed_from_daily_context(
        self,
        trade_date: str,
        all_codes: Iterable[str],
        daily_ctx_getter: Callable[[str, str], Dict[str, Any]],
        seed_ts: float = 0.0,
    ) -> int:
        """基于截至昨日的日线预计算三类种子，绝不修改 is_structure_prejudged。

        1. 10V 上方演进种子;
        2. 10V 首次站上/回测承接种子;
        3. 水下止跌基座种子 (underwater_base_pool)。
        仅记录 candidate_seeded_ts，绝不计为早发现时点！
        """
        self.current_trade_date = trade_date
        ts = seed_ts if seed_ts > 0 else time.time()
        count = 0

        scored_seeds: List[Tuple[float, str, str, float, float, float]] = []

        for raw_code in all_codes:
            code = str(raw_code).zfill(6)
            if code in self.candidates:
                continue
            daily = daily_ctx_getter(code, trade_date) or {}
            if not daily:
                continue

            v10 = float(daily.get("vwap10") or 0.0)
            c_pre = float(daily.get("close_pre1") or 0.0)
            lo_pre = float(daily.get("lo_pre1") or 0.0)
            lo_10 = float(daily.get("lo_10d") or 0.0)
            amp_6 = float(daily.get("amp_6d") or daily.get("amp_10d") or 0.0)
            disp = float(daily.get("vwap_disp") or 99.0)

            if v10 <= 0.0 or c_pre <= 0.0:
                continue

            reason = ""
            seed_score = 0.0
            # 1. 10V 上方演进种子 (必须具备结构预判底色、或箱体就绪、或昨日强突破、或多日站稳收敛)
            is_surf = (
                bool(daily.get("is_structure_prejudged"))
                or bool(daily.get("is_box10_ready"))
                or bool(daily.get("prev_strong_vwap"))
                or (
                    c_pre >= v10
                    and int(daily.get("vwap10_hold_days") or 0) >= 3
                    and disp <= 3.5
                    and amp_6 <= 16.0
                    and float(daily.get("prev_close_pos") or 0.0) >= 0.55
                )
            )
            if is_surf:
                reason = "premarket_10v_surfing_seed"
                seed_score = 80.0 + (30.0 if daily.get("is_structure_prejudged") else 0.0) + (20.0 if daily.get("is_box10_ready") else 0.0) + (15.0 if daily.get("wash_quality") == 1.0 else 0.0) + (10.0 if daily.get("prev_strong_vwap") == 1.0 else 0.0) - min(20.0, disp * 2.0)

            # 2. 10V 首次站上/回测承接种子 (昨低曾回踩测试 10V 附近且收盘站回)
            elif (
                lo_pre <= v10 * 1.015
                and c_pre >= v10 * self.config.vwap10_tolerance_break
                and int(daily.get("vwap10_touch_count") or 0) >= 2
                and float(daily.get("prev_close_pos") or 0.0) >= 0.50
                and amp_6 <= 18.0
            ):
                reason = "premarket_10v_reclaim_seed"
                seed_score = 70.0 + int(daily.get("vwap10_touch_count") or 0) * 2.0 - disp * 2.0

            # 3. 水下止跌基座种子 (underwater_base_pool: 处于 10V 水下，振幅收敛，且低点明确止跌)
            else:
                dist_v10 = (c_pre / v10 - 1.0) * 100.0
                is_underwater = (self.config.underwater_min_depth <= dist_v10 < 0.0)
                is_amp_tight = (amp_6 <= self.config.underwater_max_amp)
                is_low_lift = lo_10 > 0.0 and lo_pre > 0.0 and (
                    lo_pre > lo_10 * 1.005
                    or (c_pre >= lo_10 * 1.02 and float(daily.get("prev_close_pos") or 0.0) >= 0.50)
                )
                if is_underwater and is_amp_tight and is_low_lift:
                    reason = "premarket_underwater_base_seed"
                    seed_score = 60.0 + max(0.0, 18.0 - amp_6) + (10.0 if float(daily.get("prev_close_pos") or 0.0) >= 0.6 else 0.0)

            if reason:
                scored_seeds.append((seed_score, code, reason, v10, c_pre, amp_6))

        # 按质量打分降序排列，并受 premarket_seed_budget (默认 350) 约束
        scored_seeds.sort(key=lambda x: x[0], reverse=True)
        picked_seeds = scored_seeds[: self.config.premarket_seed_budget]

        for _, code, reason, v10, c_pre, amp_6 in picked_seeds:
            secs = self.sector_engine.get_stock_sectors(code)
            pri_sec = secs[0][0] if secs else "industry:未分类"
            act = CandidateActivation(
                code=code,
                trade_date=trade_date,
                ts=ts,
                source="premarket_seed",
                reason=reason,
                sector=pri_sec,
                evidence_ids={"v10": v10, "close_pre": c_pre, "amp_6d": amp_6},
                candidate_seeded_ts=ts,
            )
            self.candidates[code] = act
            count += 1

        self.premarket_seed_completed = True
        return count

    # -----------------------------------------------------------------
    # 路径 2: 盘中板块激活 (intraday_sector_pulse)
    # -----------------------------------------------------------------
    @_state_locked
    def activate_from_sector_pulse(
        self,
        trade_date: str,
        event_ts: float,
        sector_pulse: SectorPulse,
        quotes_map: Dict[str, Dict[str, Any]],
        daily_ctx_getter: Callable[[str, str], Dict[str, Any]],
    ) -> List[str]:
        """当板块脉冲处于确认群起状态时，激活该板块成员加入候选池。

        不等待 2.2% 涨幅、不要求昨涨，不受 Top600 / scored[:20] 截断。
        记录 candidate_activated_ts。
        """
        if not sector_pulse.is_confirmed:
            return []

        activated_codes = []
        members = self.sector_engine._sector_members_cache.get(sector_pulse.sector_key, set())

        for c in sorted(members):
            if c in self.candidates:
                continue

            q = quotes_map.get(c)
            if not q:
                continue
            if not quote_is_fresh(q, event_ts):
                continue
            px = _finite(q.get("price") or q.get("trade") or q.get("close"))
            if px <= 0.0:
                continue

            daily = daily_ctx_getter(c, trade_date)
            v10 = float(daily.get("vwap10") or 0.0) if daily else 0.0
            dist_v10 = ((px / v10 - 1.0) * 100.0) if v10 > 0 else float("nan")

            # 只要在脉冲中有正向增量，或属于水下基座/迫近 10V
            is_active_member = any(m["code"] == c for m in sector_pulse.active_members)
            is_near_10v = (self.config.underwater_min_depth <= dist_v10 <= self.config.underwater_max_depth)

            if is_active_member or is_near_10v:
                # 检查全局盘中激活预算控制
                if (self.intraday_activated_count >= self.config.global_intraday_budget
                        or getattr(self, "_frame_activation_remaining", self.config.intraday_activation_budget) <= 0):
                    if c not in self.budget_delayed_queue:
                        self.budget_delayed_queue.append(c)
                        self.budget_delayed_count += 1
                    continue

                act = CandidateActivation(
                    code=c,
                    trade_date=trade_date,
                    ts=event_ts,
                    source="intraday_sector_pulse",
                    reason=f"pulse_confirmed_{sector_pulse.sector_key}",
                    sector=sector_pulse.sector_key,
                    evidence_ids={"pulse_state": sector_pulse.state, "dist_v10": dist_v10},
                    candidate_activated_ts=event_ts,
                )
                self.candidates[c] = act
                activated_codes.append(c)
                self.intraday_activated_count += 1
                self._intraday_activated_codes.add(c)
                self._frame_activation_remaining = getattr(self, "_frame_activation_remaining", self.config.intraday_activation_budget) - 1

        return activated_codes

    # -----------------------------------------------------------------
    # 独立结构发现：板块未群起也可以观察，不提升核心领涨确认级别。
    # -----------------------------------------------------------------
    def _activate_from_structure(self, trade_date, event_ts, quotes_map, daily_ctx_getter, obs_map):
        structures = {}
        ranked = []
        rejected: Dict[str, int] = {}
        fresh_count = 0
        for code, q in quotes_map.items():
            if not quote_is_fresh(q, event_ts):
                rejected["stale_quote"] = rejected.get("stale_quote", 0) + 1
                continue
            fresh_count += 1
            from ats.fusion.local_turnover import advance
            local = advance(self.local_turnover_state.get(code), q, event_ts)
            self.local_turnover_state[code] = local
            daily = daily_ctx_getter(code, trade_date) or {}
            dual = evaluate_10v_quality(daily, obs_map.get(code), trade_date,
                today_vwap=_finite(q.get("vwap")),
                today_volume=_finite(q.get("volume") or q.get("vol")), evaluated_at=event_ts)
            ref = (dual.dynamic_10v if dual.dynamic_10v_usable else
                   dual.static_10v if dual.static_quality == "verified_amt_vol" else 0.0)
            q_struct = q if q.get("open_low_max_pullback_pct") is not None else {
                **q, "open_low_max_pullback_pct": self.config.open_low_max_pullback_pct
            }
            evidence = build_structure_strength(q_struct, daily, ref)
            history_ratio = _finite(q.get("history_volume_ratio"), float("nan"))
            evidence["history_volume_ratio"] = history_ratio if math.isfinite(history_ratio) else None
            evidence.update(freshness="same_day", source=q.get("source", "quote"), trade_date=trade_date)
            evidence["local_turnover"] = {k: v for k, v in local.items() if k != "points"}
            if evidence["qualified"] or code in self.candidates:
                structures[code] = evidence
            pending_history = (code in self.candidates
                and self.candidates[code].evidence_ids.get("awaiting_structure_activation"))
            if evidence["qualified"] and (code not in self.candidates or pending_history):
                ranked.append((self._structure_rank_score(code, evidence, independent_discovery=True), code))
            elif not evidence["qualified"]:
                reason = evidence["reason"]
                rejected[reason] = rejected.get(reason, 0) + 1
        ranked.sort(key=lambda item: (-item[0], item[1]))
        deferred = len(ranked[self.config.structure_candidate_budget:])
        for _, code in ranked[:self.config.structure_candidate_budget]:
            if self._frame_activation_remaining <= 0:
                deferred += 1
                continue
            if code in self.candidates:
                self.candidates[code].evidence_ids["awaiting_structure_activation"] = False
                self.candidates[code].candidate_activated_ts = event_ts
                if code in self.seats:
                    self.seats[code].candidate_activated_ts = event_ts
                self._frame_activation_remaining -= 1
                continue
            sectors = self.sector_engine.get_stock_sectors(code)
            sector = sectors[0][0] if sectors else "industry:未分类"
            self.candidates[code] = CandidateActivation(
                code, trade_date, event_ts, "intraday_structure", "independent_structure", sector,
                evidence_ids={"structure_strength": structures[code]}, candidate_activated_ts=event_ts)
            self._frame_activation_remaining -= 1
        self.frame_diagnostics = dict(trade_date=trade_date, event_ts=event_ts,
            quote_count=len(quotes_map), fresh_quote_count=fresh_count,
            structure_qualified=sum(e["qualified"] for e in structures.values()),
            structure_deferred=deferred, rejection_counts=rejected,
            structure_budget_semantics="new_candidates_ranked_each_frame")
        return structures

    # -----------------------------------------------------------------
    # 路径 3: 跨日继承 (cross_day_carry)
    # -----------------------------------------------------------------
    @_state_locked
    def carry_from_previous_day(
        self,
        trade_date: str,
        carried_states: Dict[str, StockSeatState],
        carry_ts: float = 0.0,
    ) -> int:
        """昨日处于 BOTTOM_WATCH / TREND_WATCH / CORE_LEADER 的标的优先恢复入候选池。"""
        self.current_trade_date = trade_date
        ts = carry_ts if carry_ts > 0 else time.time()
        count = 0

        for code, old_st in carried_states.items():
            if (old_st.seat in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER")
                    or old_st.evidence.get("tracking_reserve")):
                act = CandidateActivation(
                    code=code,
                    trade_date=trade_date,
                    ts=ts,
                    source="cross_day_carry",
                    reason=f"carried_from_{old_st.seat}",
                    sector=old_st.primary_sector,
                    candidate_seeded_ts=ts,
                )
                self.candidates[code] = act
                # 初始化席位状态，等待新鲜行情到达后重评
                st = StockSeatState(
                    code=code,
                    trade_date=trade_date,
                    seat=old_st.seat,
                    sector_confirm_state="PENDING_SECTOR",
                    primary_sector=old_st.primary_sector,
                    first_observed_ts=old_st.first_observed_ts,
                    first_observed_ts_today=0.0, # 跨日继承重置当日首次观察时点，今日必须产生当日有效异动才计早涨
                    first_10v_reclaim_ts=old_st.first_10v_reclaim_ts,
                    seat_enter_ts=ts,
                    eviction_reason=old_st.eviction_reason,
                    evidence={"freshness": "awaiting_quote", "source": "cross_day_carry", "trade_date": trade_date,
                              "historical_observation": True,
                              "selection_evidence": {"status": "unknown", "native_finance": copy.deepcopy(
                                  (old_st.evidence.get("selection_evidence") or {}).get("native_finance"))},
                              "previous_session": {"trade_date": old_st.trade_date,
                                  "sustained_bars": old_st.sustained_bars,
                                  "max_drawdown_pct": old_st.max_drawdown_pct,
                                  "peak_price": old_st.peak_price, "watch_score": old_st.watch_score,
                                  "structure_strength": copy.deepcopy(old_st.evidence.get("structure_strength", {}))},
                              "ever_ranked": bool(old_st.evidence.get("ever_ranked")),
                              "tracking_reserve": bool(old_st.evidence.get("tracking_reserve")),
                              "open_low_first_valid_ts": 0.0,
                              "open_low_last_valid_ts": 0.0,
                              "open_low_vwap_streak": 0,
                              "open_low_vwap_confirmed": False},
                )
                self.seats[code] = st
                count += 1

        return count

    # -----------------------------------------------------------------
    # 席位评分函数 (分席位独立打分，绝不混排)
    # -----------------------------------------------------------------
    def compute_base_watch_score(
        self,
        quote: Dict[str, Any],
        daily: Dict[str, Any],
        pulse: Optional[SectorPulse],
    ) -> float:
        """底部潜伏观察席打分：低点抬升、振幅收敛、分时承接稳固。"""
        px = float(quote.get("price") or quote.get("trade") or quote.get("close") or 0.0)
        vw = float(quote.get("vwap") or 0.0)
        bias_vwap = ((px / vw - 1.0) * 100.0) if vw > 0 else 0.0
        vol_r = float(quote.get("ratio") or quote.get("vol_ratio") or 1.0)
        amp_6d = float(daily.get("amp_6d") or daily.get("amp_10d") or 15.0)

        score = 50.0 + max(0.0, 20.0 - amp_6d) + min(10.0, bias_vwap * 5.0) + min(10.0, vol_r * 3.0)
        if pulse and pulse.is_confirmed:
            score += 15.0
        return round(score, 2)

    def compute_trend_watch_score(
        self,
        quote: Dict[str, Any],
        daily: Dict[str, Any],
        pulse: Optional[SectorPulse],
        dual_10v: Dual10VQuality,
    ) -> float:
        """10V 趋势观察席打分：10V 站稳程度、前9日量价完整度、分时双线上方。"""
        px = float(quote.get("price") or quote.get("trade") or quote.get("close") or 0.0)
        vw = float(quote.get("vwap") or 0.0)
        pct = float(quote.get("percent") or quote.get("pct") or 0.0)

        ref_10v = dual_10v.dynamic_10v if dual_10v.dynamic_10v_usable else dual_10v.static_10v
        bias_10v = ((px / ref_10v - 1.0) * 100.0) if ref_10v > 0 else 0.0
        bias_vwap = ((px / vw - 1.0) * 100.0) if vw > 0 else 0.0

        score = 70.0 + min(15.0, bias_10v * 3.0) + min(10.0, bias_vwap * 4.0) + min(10.0, pct * 0.5)
        if dual_10v.dynamic_10v_usable:
            score += 10.0
        if pulse and pulse.is_confirmed:
            score += 15.0
        return round(score, 2)

    def _is_independent_structure_candidate(self, code: str) -> bool:
        candidate = self.candidates.get(code)
        return bool(candidate and candidate.source in ("intraday_structure", "historical_strength", "fused_signal")
                    and candidate.reason == "independent_structure")

    def _structure_rank_score(self, code: str, strength: Dict[str, Any], independent_discovery: bool = False) -> float:
        score = _finite(strength.get("score"))
        if independent_discovery or self._is_independent_structure_candidate(code):
            score -= _finite(strength.get("vwap_extension_penalty"))
        return round(score, 2)

    def compute_leader_race_score(
        self,
        quote: Dict[str, Any],
        pulse: Optional[SectorPulse],
        state: StockSeatState,
        event_ts: float = 0.0,
    ) -> float:
        """核心领涨席赛马打分：早涨、多涨、少回落、板块超额持续。"""
        pct = float(quote.get("percent") or quote.get("pct") or 0.0)
        sec_alpha = state.alpha_vs_sector
        mdd = state.max_drawdown_pct

        # 基础得分：涨幅权重 + 板块超额权重 - 回撤惩罚
        score = 100.0 + min(30.0, pct * 2.0) + min(20.0, sec_alpha * 4.0) - min(25.0, mdd * 5.0)

        # “早涨”先发优势进入评分核心：严格使用当日首次观察时间，杜绝跨日继承股虚假获得数万秒先发加分
        obs_today = state.first_observed_ts_today
        if obs_today <= 0.0 and state.first_observed_ts > 0.0:
            # 仅在非跨日同一交易日窗口内（时差在 24 小时以内）容许回退
            if abs(event_ts - state.first_observed_ts) <= 86400.0:
                obs_today = state.first_observed_ts

        lead_bonus = 0.0
        if pulse and pulse.first_pulse_ts > 0 and obs_today > 0 and abs(pulse.first_pulse_ts - obs_today) <= 7200.0:
            lead_gap_s = pulse.first_pulse_ts - obs_today
            if lead_gap_s > 0:
                lead_bonus += min(15.0, (lead_gap_s / 30.0) * 3.0)  # 每提前30秒加3分，最高15分
        elif obs_today > 0 and event_ts > obs_today and abs(event_ts - obs_today) <= 28800.0:
            early_m = (event_ts - obs_today) / 60.0
            lead_bonus += min(10.0, early_m * 0.5)

        score += lead_bonus
        return round(score, 2)

    # -----------------------------------------------------------------
    # 主驱动入口: step_frame (原子批处理，严格时序)
    # -----------------------------------------------------------------
    @_state_locked
    def step_frame(
        self,
        trade_date: str,
        event_ts: float,
        quotes_map: Dict[str, Dict[str, Any]],
        daily_ctx_getter: Callable[[str, str], Dict[str, Any]],
        obs_evidence_map: Optional[Dict[str, Dict[str, Any]]] = None,
        market_pct: float = 0.0,
        source: str = "live_snapshot",
    ) -> Dict[str, StockSeatState]:
        """按 (trade_date, event_ts, code) 顺序推进状态机。

        1. 先更新全市场 SectorPulseEngine；
        2. 触发盘中板块激活入候选池；
        3. 遍历候选池，评估四席位准入、晋级、降级与淘汰；
        4. 换龙头 (LEADER_SWITCH) 与幂等提示输出。
        对重复帧幂等；迟到帧只记入审计日志。
        """
        obs_map = obs_evidence_map or {}
        if self.current_trade_date and trade_date < self.current_trade_date:
            self.late_frame_audit_log.append(dict(trade_date=trade_date, event_ts=event_ts,
                                                 reason="past_trade_date_ignored"))
            if len(self.late_frame_audit_log) > 200:
                del self.late_frame_audit_log[:50]
            return self.seats
        if self.current_trade_date and trade_date > self.current_trade_date:
            previous = dict(self.seats)
            history = copy.deepcopy(self.observation_history)
            history_diagnostics = copy.deepcopy(self.history_diagnostics)
            engine = SectorPulseEngine(config=self.config, sector_map=self.sector_engine.sector_map,
                                       theme_map=self.sector_engine.theme_map)
            fresh = HotPoolState(config=self.config, sector_engine=engine)
            fresh.alert_callback = self.alert_callback
            fresh.notifications_enabled = self.notifications_enabled
            self.__dict__.update({key: value for key, value in fresh.__dict__.items() if key != "_state_lock"})
            self.carry_from_previous_day(trade_date, previous, event_ts)
            self.merge_observation_history(history, trade_date, event_ts, history_diagnostics)
        market_pct = _finite(market_pct, float("nan"))
        if not math.isfinite(market_pct):
            market_pct = None

        # 1. 迟到帧与重复帧幂等拦截
        if event_ts < self.last_valid_ts:
            self.late_frame_audit_log.append({
                "trade_date": trade_date,
                "event_ts": event_ts,
                "last_valid_ts": self.last_valid_ts,
                "reason": "late_frame_ignored",
            })
            if len(self.late_frame_audit_log) > 200:
                del self.late_frame_audit_log[:50]
            return self.seats

        if event_ts == self.last_valid_ts and trade_date == self.current_trade_date:
            # 重复时间戳帧，直接返回（幂等，不重复产生事件）
            return self.seats

        self.last_valid_ts = event_ts
        self.current_trade_date = trade_date
        self._frame_activation_remaining = self.config.intraday_activation_budget
        self._frame_alerts = []
        if self._recovery_needs_warmup:
            self._recovery_warmup_until = event_ts + self.config.pulse_window_sec
            self._recovery_needs_warmup = False

        # 陈旧席位保留履历，但不得参与今日排名、换龙头或占用有效席位容量。
        for code, st in self.seats.items():
            if not quote_is_fresh(quotes_map.get(code) or {}, event_ts):
                st.evidence["freshness"] = "stale"

        # Step 1: 先更新全市场板块脉冲
        pulses = self.sector_engine.step_frame(
            trade_date=trade_date,
            event_ts=event_ts,
            quotes_map=quotes_map,
            market_pct=market_pct,
            source=source,
        )

        # 结构候选先按质量竞争预算，避免代码顺序/大板块先占满名额。
        structures = self._activate_from_structure(
            trade_date, event_ts, quotes_map, daily_ctx_getter, obs_map)
        self.frame_diagnostics["source"] = source

        # Step 2: 盘中板块群起激活候选
        for pulse in pulses.values():
            if pulse.is_confirmed:
                self.activate_from_sector_pulse(
                    trade_date=trade_date,
                    event_ts=event_ts,
                    sector_pulse=pulse,
                    quotes_map=quotes_map,
                    daily_ctx_getter=daily_ctx_getter,
                )

        # 先评估准入，再统一分配容量；未取得席位不能留下虚假的首次观察/提示。
        admissions = {"TREND_WATCH": [], "BOTTOM_WATCH": []}
        # Step 3: 按快照依次更新候选池中各 code 的席位状态
        for code in sorted(self.candidates):
            q = quotes_map.get(code)
            if not q:
                continue

            px = _finite(q.get("price") or q.get("trade") or q.get("close"))
            if px <= 0.0:
                continue

            # 逐股行情时间戳门禁：陈旧/延迟行情坚决跳过席位评估，绝不放行不可靠数据
            q_ts = _finite(q.get("ts") or q.get("timestamp"))
            if not quote_is_fresh(q, event_ts):
                continue
            previous_state = self.seats.get(code)
            newly_admitted_candidate = (self.candidates[code].candidate_activated_ts == event_ts
                and previous_state is not None and previous_state.seat == "NONE"
                and previous_state.evidence.get("admission_status") == "history_activation_budget_wait")
            if (previous_state and q_ts <= previous_state.evidence.get("last_quote_ts", 0.0)
                    and not newly_admitted_candidate):
                continue

            daily = daily_ctx_getter(code, trade_date) or {}
            obs_ev = obs_map.get(code)
            today_vw = float(q.get("vwap") or 0.0)
            today_vol = float(q.get("volume") or q.get("vol") or 0.0)
            open_px = float(q.get("open") or px)
            pct = _finite(q.get("percent", q.get("pct")))

            # 评估 10V 双轨质量
            dual_10v = evaluate_10v_quality(
                daily_ctx=daily,
                obs_evidence=obs_ev,
                trade_date=trade_date,
                today_vwap=today_vw,
                today_volume=today_vol,
                evaluated_at=event_ts,
            )

            # 获取所属板块及最佳脉冲状态
            stock_secs = self.sector_engine.get_stock_sectors(code)
            best_pulse: Optional[SectorPulse] = None
            pri_sec = stock_secs[0][0] if stock_secs else "industry:未分类"

            for s_key, _, _ in stock_secs:
                p = pulses.get(s_key)
                if p and (best_pulse is None or (p.is_confirmed, p.active_count) > (best_pulse.is_confirmed, best_pulse.active_count)):
                    best_pulse = p
                    pri_sec = s_key

            is_sector_confirmed = (best_pulse is not None and best_pulse.is_confirmed)
            sec_confirm_state = "SECTOR_CONFIRMED" if is_sector_confirmed else "PENDING_SECTOR"

            # 现有个股席位状态
            st = self.seats.get(code)
            if st is None:
                st = StockSeatState(
                    code=code,
                    trade_date=trade_date,
                    seat="NONE",
                    sector_confirm_state=sec_confirm_state,
                    primary_sector=pri_sec,
                    candidate_seeded_ts=self.candidates[code].candidate_seeded_ts,
                    candidate_activated_ts=self.candidates[code].candidate_activated_ts,
                )
                self.seats[code] = st

            st.last_valid_ts = event_ts
            st.primary_sector = pri_sec
            st.sector_confirm_state = sec_confirm_state

            # 记录最新现价与涨幅
            st.price = px
            st.pct = pct

            # 更新最高价与回撤
            pending_history = self.candidates[code].evidence_ids.get("awaiting_structure_activation")
            if pending_history:
                pass  # 观察轨迹另存；未通过激活预算的历史候选不提前改变准入后的回撤评分。
            elif px > st.peak_price:
                st.peak_price = px
            elif st.peak_price > 0.0:
                dd = (st.peak_price - px) / st.peak_price * 100.0
                if dd > st.max_drawdown_pct:
                    st.max_drawdown_pct = round(dd, 2)

            # 计算个股对所属板块的超额
            sec_pct = best_pulse.sector_alpha_pct + market_pct if best_pulse and market_pct is not None else pct
            st.alpha_vs_sector = round(pct - sec_pct, 2)

            # 当日新鲜个股量价承接与正向增量异动动能（真实量价门禁，严禁缺 VWAP 或缺量比伪装通过）
            # 必须满足：1. 具备真实分时 VWAP 且现价站稳；2. 具备正向短窗增量或拉升动能；3. 具备真实且有效的量比承接
            vol_r = float(q.get("ratio") or q.get("vol_ratio") or 0.0)
            has_real_vw = bool(today_vw > 0.0)
            above_vwap = (has_real_vw and px >= today_vw * (1.0 + self.config.intraday_min_bias_vwap / 100.0))
            pw = self.sector_engine._price_windows.get(code) or []
            delta_p = (pct - pw[0][2]) if len(pw) > 1 else (pct if px >= open_px else 0.0)
            has_momentum = (delta_p >= self.config.intraday_min_delta_pct or (pct >= 1.2 and px >= open_px))
            vol_valid = (vol_r >= self.config.intraday_min_vol_ratio)

            has_intraday_support = (above_vwap and has_momentum and vol_valid)
            has_strategy_obs = (
                isinstance(obs_ev, dict)
                and obs_ev.get("trade_date", trade_date) == trade_date
                and obs_ev.get("freshness") == "same_day"
                and any(
                    isinstance(obs_ev.get("early_signals", {}).get(k), dict)
                    and obs_ev["early_signals"][k].get("value") == 1
                    for k in ("sig_bottom", "sig_launch", "sig_start", "has_bottom_base")
                )
            )
            strength = dict(structures.get(code) or {})
            has_self_evidence = (has_intraday_support or has_strategy_obs or strength.get("qualified", False))

            # 有效 10V 支撑与站上（严格质量门禁：拒绝不可靠数据放行）
            # 若动态 10V 可用，使用动态 10V；若不可用，仅在静态质量为 verified_amt_vol 时才允许作为趋势基准
            # 质量为 tp_fallback (前9日量价缺失的典型价回退) 或 unavailable 时，严禁用于 10V 突破/趋势判定
            if dual_10v.dynamic_10v_usable and dual_10v.dynamic_10v is not None and dual_10v.dynamic_10v > 0:
                ref_10v = float(dual_10v.dynamic_10v)
            elif dual_10v.static_quality == "verified_amt_vol" and dual_10v.static_10v > 0:
                ref_10v = float(dual_10v.static_10v)
            else:
                ref_10v = 0.0

            is_above_10v = (ref_10v > 0.0 and px >= ref_10v * self.config.vwap10_tolerance_retest)
            is_break_10v = (ref_10v > 0.0 and px < ref_10v * self.config.vwap10_tolerance_break)
            st.is_above_10v = bool(is_above_10v)
            st.ref_10v = round(ref_10v, 3)

            from ats.fusion.hot_pool_history import advance_open_low_streak
            ol_source = [str(source), str(q.get("source") or source),
                         str(strength.get("evidence_quality") or "unverified"),
                         str(q.get("open_source") or ""), str(q.get("vwap_source") or "")]
            same_source = st.evidence.get("open_low_streak_source") == ol_source
            ol_first, ol_last, ol_streak, ol_confirmed = advance_open_low_streak(
                float(st.evidence.get("open_low_first_valid_ts") or 0.0) if same_source else 0.0,
                float(st.evidence.get("open_low_last_valid_ts") or 0.0) if same_source else 0.0,
                int(st.evidence.get("open_low_vwap_streak") or 0) if same_source else 0,
                q_ts,
                bool(strength.get("open_low_vwap_frame")),
                min_gap_s=self.config.open_low_min_confirm_gap_s,
                max_gap_s=self.config.open_low_max_confirm_gap_s,
            )
            ol_confirmed = bool(ol_confirmed and ol_streak >= self.config.open_low_min_confirm_bars)
            strength["open_low_vwap_confirmed"] = ol_confirmed
            strength["open_low_source_identity"] = ol_source
            daily_ol_info = q.get("daily_open_low") or st.evidence.get("daily_open_low") or {"status": "unknown"}

            st.evidence.update(freshness="same_day", source=source, trade_date=trade_date,
                               dual_10v=asdict(dual_10v),
                               last_quote_ts=q_ts, structure_strength=strength,
                               intraday_supported=bool(above_vwap and vol_valid),
                               sector_freshness=best_pulse.freshness if best_pulse else "unavailable",
                               open_low_first_valid_ts=ol_first,
                               open_low_last_valid_ts=ol_last,
                               open_low_vwap_streak=ol_streak,
                               open_low_streak_source=ol_source,
                               open_low_vwap_confirmed=ol_confirmed,
                               daily_open_low=daily_ol_info)
            from ats.fusion.finance_evidence import merge_cap
            selection = copy.deepcopy(q.get("selection_evidence") or {"status": "unknown"})
            actual_amount = _finite(q.get("amount"), float("nan"))
            if q.get("source") == "sina_observer_readonly" and math.isfinite(actual_amount) and actual_amount > 0:
                selection.update(liquidity_amount_yuan=actual_amount, liquidity_source=q["source"],
                                 liquid=actual_amount >= 1e8)
            prior_finance = (st.evidence.get("selection_evidence") or {}).get("native_finance")
            selection = merge_cap(selection, code, px, q_ts, event_ts, retained=prior_finance)
            st.evidence["selection_evidence"] = selection
            st.evidence["local_turnover"] = strength.get("local_turnover") or {}
            st.evidence["seat_scores"] = {
                "BOTTOM_WATCH": self.compute_base_watch_score(q, daily, best_pulse),
                "TREND_WATCH": self.compute_trend_watch_score(q, daily, best_pulse, dual_10v),
                "CORE_LEADER": self.compute_leader_race_score(q, best_pulse, st, event_ts),
            }
            if strength and "score" in strength:
                # 独立结构来源对过度高于分时 VWAP 的候选降权，资格门禁保持不变。
                st.evidence["seat_scores"]["TREND_WATCH"] = round(
                    st.evidence["seat_scores"]["TREND_WATCH"] * .5
                    + self._structure_rank_score(code, strength) * .5, 2)
            if st.seat in st.evidence["seat_scores"]:
                st.watch_score = st.evidence["seat_scores"][st.seat]
            st.evidence["today_self_evidence"] = bool(has_self_evidence)

            # -------------------------------------------------------------
            # 四席位状态转移逻辑 (准入、晋级、降级、淘汰)
            # -------------------------------------------------------------
            current_seat = st.seat
            if self.candidates[code].evidence_ids.get("awaiting_structure_activation"):
                st.evidence["admission_status"] = "history_activation_budget_wait"
                continue
            if event_ts < self._recovery_warmup_until:
                st.evidence["freshness"] = "warming_up"
                continue

            # 1. 未入席 (NONE) -> 准入判定
            if current_seat == "NONE":
                # 准入 10V 趋势观察席 (TREND_WATCH)
                # 必须：有效 10V 结构 + 当日自身新鲜量价承接/异动
                if is_above_10v and has_self_evidence:
                    if (not self._is_independent_structure_candidate(code)
                            or strength.get("qualified")):
                        reason = "independent_structure" if strength.get("qualified") else "10v_structure_reclaim"
                        admissions["TREND_WATCH"].append((st, reason, px, best_pulse))
                    else:
                        st.evidence["admission_status"] = "independent_structure_wait"

                # 准入底部潜伏观察席 (BOTTOM_WATCH)
                # 必须同时具备：① 昨日水下低点止跌/收敛的底部证据；② 当日自身新鲜量价承接/异动
                # 严禁无自身承接的跟风股仅凭“板块群起＋昨日底部结构”入席！
                elif has_self_evidence:
                    amp_6d = float(daily.get("amp_6d") or daily.get("amp_10d") or 20.0)
                    c_pre = float(daily.get("close_pre1") or 0.0)
                    lo_pre = float(daily.get("lo_pre1") or 0.0)
                    lo_10 = float(daily.get("lo_10d") or 0.0)
                    dist_v10 = ((c_pre / ref_10v - 1.0) * 100.0) if ref_10v > 0 else float("nan")

                    is_underwater = (self.config.underwater_min_depth <= dist_v10 < 0.0)
                    is_amp_tight = (amp_6d <= self.config.underwater_max_amp)
                    is_low_lift = c_pre > 0.0 and lo_pre > 0.0 and lo_10 > 0.0 and (
                        lo_pre > lo_10 * 1.005
                        or (c_pre >= lo_10 * 1.02 and float(daily.get("prev_close_pos") or 0.0) >= 0.50)
                    )
                    if is_underwater and is_amp_tight and is_low_lift:
                        admissions["BOTTOM_WATCH"].append((st, "bottom_base_and_intraday_support", px, best_pulse))

            # 2. 底部潜伏观察席 (BOTTOM_WATCH)
            elif current_seat == "BOTTOM_WATCH":
                st.sustained_bars += 1
                st.watch_score = self.compute_base_watch_score(q, daily, best_pulse)

                # 晋级条件：收复 10V（且双 10V 有效核验通过）且分时 VWAP 承接稳固 -> 晋级 TREND_WATCH
                if is_above_10v and (today_vw > 0.0 and px >= today_vw):
                    self._transition_seat(st, "TREND_WATCH", event_ts, "reclaim_10v_and_vwap", px, best_pulse)
                    if st.first_10v_reclaim_ts == 0.0:
                        st.first_10v_reclaim_ts = event_ts

                # 降级/淘汰条件：跌破基座止损位或分时持续失守且板块退潮
                elif (today_vw > 0.0 and px < today_vw * 0.97) and (best_pulse is None or best_pulse.state in ("DECAY_WATCH", "EXPIRED")):
                    self._evict_stock(st, event_ts, "bottom_break_and_pulse_decay", px, best_pulse)

            # 3. 10V 趋势观察席 (TREND_WATCH)
            elif current_seat == "TREND_WATCH":
                st.sustained_bars += 1
                st.watch_score = st.evidence["seat_scores"]["TREND_WATCH"]

                # 晋级条件：在 10V 与当日 VWAP 双线上方，板块已确认，且超额扩张 -> 晋级 CORE_LEADER
                if (
                    is_above_10v
                    and (today_vw > 0.0 and px >= today_vw)
                    and is_sector_confirmed
                    and st.alpha_vs_sector >= 1.0
                    and st.max_drawdown_pct <= 2.5
                    and strength.get("stage") != "TREND_RETEST"
                ):
                    self._transition_seat(st, "CORE_LEADER", event_ts, "lead_race_breakout", px, best_pulse)

                # 降级/淘汰条件：连续失守 10V 且失去分时 VWAP 承接
                elif is_break_10v and (today_vw > 0.0 and px < today_vw):
                    self._evict_stock(st, event_ts, "break_10v_and_vwap_support", px, best_pulse)

            # 4. 核心领涨席 (CORE_LEADER)
            elif current_seat == "CORE_LEADER":
                if market_pct is None or best_pulse is None or best_pulse.freshness != "same_day":
                    continue
                st.sustained_bars += 1
                st.watch_score = self.compute_leader_race_score(q, best_pulse, st, event_ts=event_ts)

                # 降级条件：超额衰减或回撤过大，退回 TREND_WATCH
                if st.alpha_vs_sector < 0.0 or st.max_drawdown_pct > 3.5 or not is_sector_confirmed:
                    self._transition_seat(st, "TREND_WATCH", event_ts, "leader_alpha_decay", px, best_pulse)

                # 淘汰条件：严重破位失守 10V
                elif is_break_10v:
                    self._evict_stock(st, event_ts, "leader_break_10v", px, best_pulse)

            # 5. 降级/淘汰记录席 (EVICTED)
            elif current_seat == "EVICTED":
                if (event_ts - st.evicted_ts) < 300.0:
                    continue
                if (self._is_independent_structure_candidate(code) and not strength.get("qualified")
                        and strength.get("reason") != "retest_observation_only"):
                    continue
                # 重新站回结构且再次确认个股自身承接与板块共振才允许恢复 (rearm)
                if is_above_10v and has_self_evidence and (is_sector_confirmed or strength.get("qualified")):
                    admissions["TREND_WATCH"].append((st, "rearmed_structure_reclaim", px, best_pulse))

        # Step 4: 检查板块内换龙头 (LEADER_SWITCH 并腾出旧席位)
        self._check_leader_switches(event_ts)

        # Step 5: 执行席位容量上限 (Top-N 强制修剪与动态换血)
        self._enforce_seat_capacities(event_ts, admissions)
        for st in self.seats.values():
            if st.seat in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER") and self._seat_is_current(st, event_ts):
                st.evidence["ever_ranked"] = True
        self._update_tracking_reserve(event_ts)
        for st in self.seats.values():
            if (not st.first_observed_ts_today and st.evidence.get("today_self_evidence")
                    and (st.seat in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER")
                         or st.evidence.get("tracking_reserve"))
                    and self._seat_is_current(st, event_ts)):
                st.first_observed_ts_today = event_ts

        # Step 6: 消费盘中延时队列
        self._consume_delayed_budget(trade_date, event_ts, quotes_map, daily_ctx_getter)
        from ats.fusion.hot_pool_history import record_strength
        ev_lt = time.localtime(event_ts)
        ev_hm = ev_lt.tm_hour * 60 + ev_lt.tm_min
        for code, st in self.seats.items():
            if st.last_valid_ts != event_ts:
                continue
            strength = st.evidence.get("structure_strength") or {}
            if not (strength.get("qualified") or strength.get("open_low_vwap_confirmed")
                    or st.first_observed_ts or code in self.observation_history):
                continue
            q_ts_rec = float(st.evidence.get("last_quote_ts", event_ts) or event_ts)
            q_lt = time.localtime(q_ts_rec)
            q_hm = q_lt.tm_hour * 60 + q_lt.tm_min
            is_session_close = bool(
                ev_hm >= 900
                and 897 <= q_hm <= 905
                and time.strftime("%Y-%m-%d", q_lt) == trade_date
            )
            record_strength(self.observation_history, code, trade_date,
                            q_ts_rec, st.price, strength, source, is_session_close=is_session_close)
            rows = self.observation_history[code]
            listed_now = (st.seat in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER")
                          or st.evidence.get("tracking_reserve")) and self._seat_is_current(st, event_ts)
            rows[-1].update(seat=st.seat, sustained_bars=st.sustained_bars,
                            max_drawdown_pct=st.max_drawdown_pct,
                            first_observed_ts=st.first_observed_ts,
                            first_observed_ts_today=st.first_observed_ts_today,
                            listed=bool(rows[-1].get("listed") or listed_now or st.first_observed_ts_today),
                            tracking_reserve=bool(st.evidence.get("tracking_reserve")))
        self.frame_diagnostics.update(candidate_count=len(self.candidates),
            history_codes=len(self.observation_history), history_status=self.history_diagnostics.get("status", "not_loaded"),
            tracking_reserve_count=sum(bool(s.evidence.get("tracking_reserve"))
                and self._seat_is_current(s, event_ts) for s in self.seats.values()),
            active_seat_count=sum(s.seat in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER")
                                  and self._seat_is_current(s, event_ts) for s in self.seats.values()))
        pending, self._frame_alerts = self._frame_alerts, None
        merge_reason_map = {
            "10v_structure_reclaim": "10v_structure_reclaim_open_low",
            "independent_structure": "independent_structure_open_low",
            "bottom_base_and_intraday_support": "bottom_base_and_intraday_support_open_low",
            "reclaim_10v_and_vwap": "reclaim_10v_and_vwap_open_low",
            "lead_race_breakout": "lead_race_breakout_open_low",
        }
        mergeable_transitions = (
            "FIRST_OBSERVED_BOTTOM",
            "FIRST_OBSERVED_TREND",
            "PROMOTED_TO_TREND",
            "PROMOTED_TO_CORE_LEADER",
            "REARMED",
        )
        transitioned_codes: Set[str] = set()
        for alert, st in pending:
            if st.seat == alert["seat"]:
                if alert.get("transition") in mergeable_transitions:
                    transitioned_codes.add(st.code)
                    if st.evidence.get("open_low_vwap_confirmed") is True:
                        orig_reason = str(alert.get("reason") or "")
                        alert["reason"] = merge_reason_map.get(
                            orig_reason,
                            orig_reason if orig_reason.endswith("_open_low") else f"{orig_reason}_open_low",
                        )
                        alert["merged_open_low_vwap"] = True
                        alert["open_low_multiday_suffix"] = self._build_open_low_multiday_suffix(
                            st, trade_date, event_ts
                        )
                self._deliver_alert(alert, st)
            else:
                alert["notification_suppressed"] = "not_final_seat"
        pending_shape = Counter(key for a in self.alerts_log if (key := _pending_open_low_key(a)) is not None)
        for code in sorted(self.seats):
            if code in transitioned_codes:
                continue
            st = self.seats[code]
            if st.seat not in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER"):
                continue
            if not self._seat_is_current(st, event_ts):
                continue
            if st.evidence.get("open_low_vwap_confirmed") is not True:
                continue
            if st.pct < self.config.open_low_min_alert_pct:
                continue
            if (trade_date, st.code, "OPEN_LOW_VWAP_CONFIRMED", "0") in self._emitted_alert_keys:
                continue
            if pending_shape.get((trade_date, code, st.seat), 0):
                continue
            suffix = self._build_open_low_multiday_suffix(st, trade_date, event_ts)
            emitted_alert, evicted_alerts = self._emit_alert(
                "OPEN_LOW_VWAP_CONFIRMED",
                st,
                event_ts,
                "open_low_vwap_confirmed",
                st.price,
                pulse_id="0",
                extra_fields={"open_low_multiday_suffix": suffix},
            )
            for evicted in evicted_alerts:
                key = _pending_open_low_key(evicted)
                if key is not None:
                    pending_shape[key] -= 1
            if emitted_alert is not None:
                key = _pending_open_low_key(emitted_alert)
                if key is not None:
                    pending_shape[key] += 1
        if self.notifications_enabled and not _is_running_pytest():
            for alert in self.alerts_log:
                if (alert.get("notification_delivered") is False
                        and event_ts >= alert.get("notification_retry_after", 0)):
                    st = self.seats.get(alert["code"])
                    if (st is not None and st.seat != alert["seat"]
                            and alert.get("transition") == "OPEN_LOW_VWAP_CONFIRMED"):
                        alert["notification_suppressed"] = "seat_changed"
                        alert["notification_delivered"] = None
                        continue
                    if st is not None and st.seat == alert["seat"]:
                        shape_current = (alert.get("trade_date") == trade_date
                                         and self._seat_is_current(st, event_ts)
                                         and st.evidence.get("open_low_vwap_confirmed") is True
                                         and st.pct >= self.config.open_low_min_alert_pct)
                        if alert.get("transition") == "OPEN_LOW_VWAP_CONFIRMED" and not shape_current:
                            alert["notification_suppressed"] = "signal_no_longer_current"
                            alert["notification_delivered"] = None
                            continue
                        if alert.get("merged_open_low_vwap") is True and not shape_current:
                            alert.pop("merged_open_low_vwap", None)
                            alert.pop("open_low_multiday_suffix", None)
                            alert["reason"] = str(alert.get("reason") or "").removesuffix("_open_low")
                        self._deliver_alert(alert, st)

        return self.seats

    def _check_leader_switches(self, event_ts: float) -> None:
        """检查各板块内部领涨龙头更替，并生成 LEADER_SWITCH 提示。"""
        # 按板块汇总处于 CORE_LEADER 的标的
        sec_leaders: Dict[str, List[StockSeatState]] = {}
        for st in self.seats.values():
            if st.seat == "CORE_LEADER" and st.primary_sector and self._seat_is_current(st, event_ts):
                sec_leaders.setdefault(st.primary_sector, []).append(st)

        for sec, leaders in sec_leaders.items():
            if not leaders:
                continue
            # 按 watch_score 降序排序
            leaders.sort(key=lambda s: s.watch_score, reverse=True)
            new_top = leaders[0]
            old_top_code = self.prime_leader_by_sector.get(sec)

            if old_top_code is None:
                self.prime_leader_by_sector[sec] = new_top.code
            elif old_top_code != new_top.code:
                # 发生了换龙头！
                self.prime_leader_by_sector[sec] = new_top.code
                # 换龙头必须腾出旧席位：旧龙头降级为 TREND_WATCH
                old_top_st = self.seats.get(old_top_code)
                if old_top_st and old_top_st.seat == "CORE_LEADER":
                    self._transition_seat(
                        old_top_st,
                        "TREND_WATCH",
                        event_ts,
                        f"leader_surpassed_by_{new_top.code}",
                        old_top_st.price or old_top_st.peak_price,
                    )
                pulse = self.sector_engine.pulses.get(sec)
                # 脉冲 ID 包含二次脉冲轮次计数，彻底杜绝同日二次脉冲被误去重
                p_id = f"{int(pulse.first_pulse_ts)}_{pulse.re_pulse_count}" if pulse else "0"
                self._emit_alert(
                    transition="LEADER_SWITCH",
                    st=new_top,
                    event_ts=event_ts,
                    reason=f"leader_switch_from_{old_top_code}_to_{new_top.code}",
                    price=new_top.peak_price,
                    pulse_id=p_id,
                )

    def _transition_seat(
        self,
        st: StockSeatState,
        to_seat: str,
        event_ts: float,
        reason: str,
        price: float,
        pulse: Optional[SectorPulse] = None,
    ) -> None:
        """执行席位状态转移，记录时间戳与审计事件，并发出去重后的提示。"""
        old_seat = st.seat
        st.seat = to_seat
        st.evidence["tracking_reserve"] = False
        st.seat_enter_ts = event_ts
        st.sustained_bars = 1
        st.watch_score = st.evidence.get("seat_scores", {}).get(to_seat, st.watch_score)
        if old_seat == "EVICTED":
            st.eviction_reason = ""

        if st.first_observed_ts == 0.0 and to_seat in ("BOTTOM_WATCH", "TREND_WATCH"):
            st.first_observed_ts = event_ts
        if (st.first_observed_ts_today == 0.0 and self._frame_alerts is None
                and to_seat in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER")):
            st.first_observed_ts_today = event_ts
        if to_seat in ("TREND_WATCH", "CORE_LEADER") and old_seat in ("BOTTOM_WATCH", "TREND_WATCH"):
            st.promoted_ts = event_ts

        evt = {
            "type": "SEAT_TRANSITION",
            "code": st.code,
            "trade_date": st.trade_date,
            "ts": event_ts,
            "from_seat": old_seat,
            "to_seat": to_seat,
            "reason": reason,
            "price": price,
            "first_observed_ts": st.first_observed_ts,
            "first_alert_ts": st.first_alert_ts,
        }
        self.events_log.append(evt)
        if len(self.events_log) > 500:
            del self.events_log[:100]

        # 触发去重提示 (含二次脉冲轮次后缀)
        p_id = f"{int(pulse.first_pulse_ts)}_{pulse.re_pulse_count}" if pulse else "0"
        trans_name = ""
        if old_seat == "NONE" and to_seat == "BOTTOM_WATCH":
            trans_name = "FIRST_OBSERVED_BOTTOM"
        elif old_seat == "NONE" and to_seat == "TREND_WATCH":
            trans_name = "FIRST_OBSERVED_TREND"
        elif old_seat == "BOTTOM_WATCH" and to_seat == "TREND_WATCH":
            trans_name = "PROMOTED_TO_TREND"
        elif to_seat == "CORE_LEADER":
            trans_name = "PROMOTED_TO_CORE_LEADER"
        elif old_seat == "CORE_LEADER" and to_seat == "TREND_WATCH":
            trans_name = "DEMOTED_TO_TREND"
        elif old_seat == "EVICTED" and to_seat == "TREND_WATCH":
            trans_name = "REARMED"

        if trans_name:
            self._emit_alert(trans_name, st, event_ts, reason, price, pulse_id=p_id)

    def _evict_stock(
        self,
        st: StockSeatState,
        event_ts: float,
        reason: str,
        price: float,
        pulse: Optional[SectorPulse] = None,
    ) -> None:
        """淘汰标的至 EVICTED 记录席，完整保留履历。"""
        from_seat = st.seat
        st.from_seat = from_seat
        st.seat = "EVICTED"
        st.evidence["tracking_reserve"] = False
        st.evidence["tracking_reserve_bars"] = 0
        st.evidence["reserve_counted_quote_ts"] = 0.0
        st.evicted_ts = event_ts
        st.eviction_reason = reason
        st.eviction_price = price
        st.eviction_count += 1
        st.seat_enter_ts = event_ts
        # 预算统计当日累计首次激活数，任何来源的淘汰均不返还。
        st.sustained_bars = 0

        record = {
            "from_seat": from_seat,
            "first_observed_ts": st.first_observed_ts,
            "promoted_ts": st.promoted_ts,
            "evicted_ts": event_ts,
            "eviction_reason": reason,
            "eviction_price": price,
            "eviction_count": st.eviction_count,
        }
        ev_rows = self.evicted_history.setdefault(st.code, [])
        ev_rows.append(record)
        if len(ev_rows) > 10:
            del ev_rows[:-10]
        if len(self.evicted_history) > 1000:
            oldest_key = next(iter(self.evicted_history))
            self.evicted_history.pop(oldest_key, None)

        evt = {
            "type": "SEAT_EVICTION",
            "code": st.code,
            "trade_date": st.trade_date,
            "ts": event_ts,
            "from_seat": from_seat,
            "to_seat": "EVICTED",
            "reason": reason,
            "price": price,
        }
        self.events_log.append(evt)
        if len(self.events_log) > 500:
            del self.events_log[:100]

        p_id = f"{int(pulse.first_pulse_ts)}_{pulse.re_pulse_count}" if pulse else "0"
        self._emit_alert("EVICTED", st, event_ts, reason, price, pulse_id=p_id)

    def _build_open_low_multiday_suffix(self, st: StockSeatState, trade_date: str, event_ts: float) -> str:
        """拼接可核验的多日光脚轨迹与量价承接摘要（禁用“主动买盘”字样）。"""
        from ats.fusion.hot_pool_history import open_low_history_trusted
        prev_rows = sorted(
            [r for r in self.observation_history.get(st.code, [])
             if str(r.get("trade_date") or "") < trade_date
             and open_low_history_trusted(r)],
            key=lambda r: str(r.get("trade_date") or ""),
        )
        prev_row = prev_rows[-1] if prev_rows else None
        daily_ol = st.evidence.get("daily_open_low") or {}
        daily_ok = (isinstance(daily_ol, dict) and daily_ol.get("trade_date") == trade_date
                    and daily_ol.get("status") == "ok")

        if (prev_row and prev_row.get("open_low_verified") is True
                and prev_row.get("open_low_intraday_confirmed") is True
                and prev_row.get("open_low_close_held") is True):
            prefix = f"{prev_row['trade_date']}开盘接近最低并守住分时均价，今日再次确认"
        elif (prev_row and prev_row.get("open_low_proxy") is True
                and prev_row.get("open_low_intraday_confirmed") is True):
            prefix = f"{prev_row['trade_date']}(分钟代理)曾现开盘接近最低，今日确认"
        elif daily_ok and daily_ol.get("prev1_bullish") is True:
            prefix = "昨日日线光脚收阳，今日再次确认"
        elif daily_ok and daily_ol.get("prev1_rising") is True:
            prefix = "昨日开盘近最低且收盘上涨，今日再次确认"
        else:
            prefix = "开盘即最低且连续确认分时均线主升"

        hist_verified_close = sum(
            1 for r in prev_rows[-9:]
            if (r.get("open_low_verified") is True
                and r.get("open_low_intraday_confirmed") is True
                and r.get("open_low_close_held") is True)
        )
        today_confirmed = 1 if st.evidence.get("open_low_vwap_confirmed") is True else 0
        if hist_verified_close >= 1 and today_confirmed:
            prefix += f"；历史收盘核验{hist_verified_close}次，今日盘中再次确认"
        elif daily_ok:
            k_win = int(daily_ol.get("total_k") or daily_ol.get("window") or 0)
            valid_k = int(daily_ol.get("window") or k_win)
            window_text = f"近{k_win}日" + (f"（有效{valid_k}日）" if valid_k < k_win else "")
            b_days = int(daily_ol.get("bullish_days") or 0)
            r_days = int(daily_ol.get("rising_days") or 0)
            if k_win > 0 and b_days >= 1:
                prefix += f"；截至上一交易日{window_text}日线光脚阳线{b_days}次"
            elif k_win > 0 and r_days >= 1:
                prefix += f"；截至上一交易日{window_text}开盘近最低上涨{r_days}次"

        local = st.evidence.get("local_turnover") or {}
        local_ts = _finite(local.get("last_ts"))
        if local.get("continuous_positive") is True and 0.0 <= event_ts - local_ts <= 60.0:
            prefix += "，量价承接确认"
        return prefix

    def _emit_alert(
        self,
        transition: str,
        st: StockSeatState,
        event_ts: float,
        reason: str,
        price: float,
        pulse_id: str = "0",
        extra_fields: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """按 (day, code, transition, pulse_id) 幂等去重发提示，并接入 AlertNotifier 通道。"""
        key = (st.trade_date, st.code, transition, pulse_id)
        if key in self._emitted_alert_keys:
            return None, []
        if transition != "OPEN_LOW_VWAP_CONFIRMED":
            self._emitted_alert_keys.add(key)

        if st.first_alert_ts == 0.0:
            st.first_alert_ts = event_ts

        alert = {
            "type": "ALERT",
            "transition": transition,
            "code": st.code,
            "trade_date": st.trade_date,
            "ts": event_ts,
            "time": time.strftime("%H:%M:%S", time.localtime(event_ts)),
            "seat": st.seat,
            "primary_sector": st.primary_sector,
            "sector_confirm_state": st.sector_confirm_state,
            "price": price,
            "watch_score": st.watch_score,
            "alpha_vs_sector": st.alpha_vs_sector,
            "reason": reason,
            "pulse_id": pulse_id,
            "first_observed_ts": st.first_observed_ts,
            "first_alert_ts": st.first_alert_ts,
        }
        if extra_fields:
            alert.update(extra_fields)
        self.alerts_log.append(alert)
        evicted_alerts = []
        if len(self.alerts_log) > 300:
            evicted_alerts = self.alerts_log[:50]
            del self.alerts_log[:50]

        # 🛡️ 席位容量超额挤出属于常规容量维护，仅记录日志，绝不进行高频突发报警打扰
        if transition == "EVICTED" and "capacity_exceeded" in str(reason):
            return alert, evicted_alerts
        if not self.notifications_enabled:
            return alert, evicted_alerts
        if self._frame_alerts is not None:
            self._frame_alerts.append((alert, st))
            return alert, evicted_alerts
        self._deliver_alert(alert, st)
        return alert, evicted_alerts

    def _deliver_alert(self, alert, st):
        transition, reason = alert["transition"], alert["reason"]
        # 降噪门禁：常规席位降级、同股高频 REARMED / LEADER_SWITCH 仅留痕 alerts_log，不反复弹窗语音轰炸
        cur_day = str(alert.get("trade_date") or st.trade_date or "")
        if cur_day and cur_day != getattr(self, "_noisy_alert_trade_date", ""):
            self._noisy_alert_trade_date = cur_day
            self._rearm_deliver_count_by_code = {}
            self._alert_deliver_cooldown_ts = {}
        alert_ts = _finite(alert.get("ts"), time.time())
        is_open_low_event = (
            transition == "OPEN_LOW_VWAP_CONFIRMED"
            or alert.get("merged_open_low_vwap") is True
        )
        if not is_open_low_event:
            if transition == "DEMOTED_TO_TREND":
                alert["notification_suppressed"] = "non_actionable_transition"
                alert["notification_delivered"] = None
                return
            if transition == "REARMED":
                rearm_cnt = int(getattr(self, "_rearm_deliver_count_by_code", {}).get(st.code, 0))
                last_ts = float(getattr(self, "_alert_deliver_cooldown_ts", {}).get((st.code, transition), 0.0))
                if rearm_cnt >= 1 or (last_ts > 0.0 and (alert_ts - last_ts) < 900.0):
                    alert["notification_suppressed"] = "rearm_cooldown"
                    alert["notification_delivered"] = None
                    return
            elif transition == "LEADER_SWITCH":
                last_ts = float(getattr(self, "_alert_deliver_cooldown_ts", {}).get((st.code, transition), 0.0))
                if last_ts > 0.0 and (alert_ts - last_ts) < 900.0:
                    alert["notification_suppressed"] = "leader_switch_cooldown"
                    alert["notification_delivered"] = None
                    return

        shape_key = (alert.get("trade_date", st.trade_date), st.code,
                     "OPEN_LOW_VWAP_CONFIRMED", str(alert.get("pulse_id") or "0")
                     if transition == "OPEN_LOW_VWAP_CONFIRMED" else "0")
        if transition == "OPEN_LOW_VWAP_CONFIRMED" and shape_key in self._emitted_alert_keys:
            alert["notification_suppressed"] = "already_delivered"
            alert["notification_delivered"] = None
            return
        if alert.get("merged_open_low_vwap") is True and shape_key in self._emitted_alert_keys:
            alert.pop("merged_open_low_vwap", None)
            alert.pop("open_low_multiday_suffix", None)
            reason = str(reason).removesuffix("_open_low")
            alert["reason"] = reason
        is_shape = transition == "OPEN_LOW_VWAP_CONFIRMED" or alert.get("merged_open_low_vwap") is True
        if is_shape and shape_key in self._uncertain_callback_keys:
            alert["callback_acceptance_unknown"] = True
        delivered = False

        # 1. 提取真实中文股票名 (sys_utils.resolve_stock_name 与 ats.fusion.names.name_of)
        stock_name = ""
        try:
            from sys_utils import resolve_stock_name
            stock_name = resolve_stock_name(st.code)
        except Exception:
            pass
        if not stock_name:
            try:
                from ats.fusion.names import name_of
                stock_name = name_of(st.code)
            except Exception:
                pass
        if not stock_name or stock_name == st.code:
            _DIGIT_MAP = {'0': '零', '1': '一', '2': '二', '3': '三', '4': '四', '5': '五', '6': '六', '7': '七', '8': '八', '9': '九'}
            digits_cn = ''.join(_DIGIT_MAP.get(c, c) for c in str(st.code))
            stock_name = f"标的{digits_cn}"

        # 2. 席位变动与理由中文转译，彻底消除下划线与英文机械音
        cn_trans = TRANSITION_CN.get(transition, str(transition).replace("_", " "))
        clean_reason_str = translate_reason_to_cn(str(reason))
        suffix = str(alert.get("open_low_multiday_suffix") or "").strip()
        if suffix:
            default_prefix = "开盘即最低且连续确认分时均线主升"
            if transition == "OPEN_LOW_VWAP_CONFIRMED":
                clean_reason_str = suffix
            elif suffix.startswith("昨日"):
                clean_reason_str = f"{clean_reason_str}；{suffix}"
            elif suffix.startswith(default_prefix):
                tail = suffix[len(default_prefix):]
                clean_reason_str = f"{clean_reason_str}{tail}"
            else:
                clean_reason_str = f"{clean_reason_str}；{suffix}"
        alert_reason = f"【梯度热榜】{stock_name} {cn_trans}：{clean_reason_str}"
        alert["reason_cn"] = clean_reason_str
        alert["alert_reason"] = alert_reason

        from ats.unified_signal_ledger import _is_pytest as _ul_is_pytest, classify_signal_tier
        event_kind = "OPEN_LOW_VWAP_CONFIRMED" if is_shape else transition
        event_tier, event_tier_reason = classify_signal_tier(event_kind, message=str(reason))
        alert["priority_tier"] = event_tier
        alert["tier_reason"] = event_tier_reason

        def _record_fact_spool(suppressed_tag: str = "") -> None:
            if _is_running_pytest() or _ul_is_pytest():
                return
            if alert.get("_spool_recorded"):
                return
            try:
                from ats.unified_signal_ledger import get_unified_ledger
                detail_obj = {
                    "seat": st.seat,
                    "reason": str(reason),
                    "tier_reason": event_tier_reason,
                    "pct": round(float(getattr(st, "pct", 0.0) or 0.0), 2),
                    "watch_score": round(float(alert.get("watch_score") or getattr(st, "watch_score", 0.0) or 0.0), 2),
                    "pulse_id": str(alert.get("pulse_id") or ""),
                }
                if suppressed_tag:
                    detail_obj["notification_suppressed"] = suppressed_tag
                get_unified_ledger().append_spool_event("ats", {
                    "event_id": f"hp:{cur_day}:{st.code}:{transition}:{alert.get('pulse_id') or '0'}",
                    "trade_date": cur_day,
                    "ts": alert_ts,
                    "source": "hot_pool",
                    "code": st.code,
                    "name": stock_name,
                    "route_id": f"hot_pool:{transition}",
                    "signal_kind": transition,
                    "priority_tier": event_tier,
                    "price": float(alert.get("price") or 0.0),
                    "detail": detail_obj,
                })
                alert["_spool_recorded"] = True
            except Exception:
                pass

        # 2.5 纯席位变动在生产校准配置下默认仅作为 P2_WATCH 资源库素材，不主动弹窗/发声
        if not is_shape and not getattr(self.config, "notify_seat_transitions", True):
            _record_fact_spool("seat_transition_p2_watch")
            alert["notification_suppressed"] = "seat_transition_p2_watch"
            alert["notification_delivered"] = False
            alert["notification_delivery_state"] = "suppressed_p2_watch"
            return

        # 2.6 实证降噪：生产校准配置下，非 CORE_LEADER 且非低开翻红的 REARMED (T1c=-1.48%, PF=0.44) 不主动弹语音扰民
        if (
            not getattr(self.config, "notify_seat_transitions", True)
            and transition == "REARMED"
            and st.seat != "CORE_LEADER"
            and float(getattr(st, "pct", 0.0) or 0.0) >= 0.0
        ):
            _record_fact_spool("empirical_low_ev_rearmed")
            alert["notification_suppressed"] = "empirical_low_ev_rearmed"
            alert["notification_delivered"] = False
            alert["notification_delivery_state"] = "suppressed_low_ev"
            return

        try:
            from ats.ui.fusion_ladder_dialog import is_hot_pool_notification_enabled
            if not is_hot_pool_notification_enabled():
                _record_fact_spool("user_disabled")
                alert["notification_suppressed"] = "user_disabled"
                alert["notification_delivered"] = False
                alert["notification_retry_after"] = time.time() + 5.0
                return
            alert.pop("notification_suppressed", None)
        except Exception:
            logger.warning("[HotPool] 无法读取通知开关，暂不投递: %s", st.code, exc_info=True)
            alert["notification_delivered"] = False
            alert["notification_retry_after"] = time.time() + 5.0
            return

        _record_fact_spool()

        # 3. 跨进程 <1ms 原子防重播检查（仅在非 pytest 真实运行环境下防止 TK 与 ATS 双开重复弹窗/发声）
        if not _is_running_pytest() and not _ul_is_pytest():
            try:
                from ats.unified_signal_ledger import get_unified_ledger
                _ledger = get_unified_ledger()
                if not _ledger.claim_alert(
                    st.code,
                    f"hotpool:{transition}",
                    channel="toast",
                    owner="ATS",
                    priority_tier=event_tier,
                    ttl_sec=300.0,
                    trade_date=cur_day or None,
                    now_ts=alert_ts,
                ):
                    alert["notification_suppressed"] = "cross_process_claimed"
                    alert["notification_delivered"] = None
                    return
            except Exception:
                pass

        # 4. 统一系统级回调投递 (直连 instock_MonitorTK._safe_on_voice_alert，进入弹窗与时间队列)
        if getattr(self, 'alert_callback', None) is not None and not alert.get("callback_acceptance_unknown"):
            try:
                result = self.alert_callback(st.code, stock_name, alert_reason)
                delivered = result is True
                if result is None:
                    # 旧回调可能已产生副作用但没有回执，不能盲目重复调用。
                    alert["callback_acceptance_unknown"] = True
                    if is_shape:
                        self._uncertain_callback_keys.add(shape_key)
            except Exception:
                logger.warning("[HotPool] 系统通知回调失败: %s", st.code, exc_info=True)

        # 4. 接入 Qt/ATS 实盘全局通知通道 (仅在存在存活 Qt GUI 进程时调用，避免 TK 无 GUI 进程空跑误标 delivered=True)
        throttled_reason = None
        try:
            import os, sys
            is_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)
            _has_qt_gui = False
            if not is_test_env:
                try:
                    from PyQt6.QtWidgets import QApplication as _QApp
                    _has_qt_gui = _QApp.instance() is not None
                except Exception:
                    _has_qt_gui = False
            if not is_test_env and _has_qt_gui:
                from ats.alert_notifier import get_alert_notifier
                notifier = get_alert_notifier()
                if notifier is not None:
                    result = notifier.notify_special_signal(
                        code=st.code,
                        name=stock_name,
                        reason=alert_reason,
                        score=float(alert.get("watch_score") or 0.0),
                        is_force=False,
                        source="梯度热榜",
                        alert_only=True,
                    )
                    if result is True:
                        delivered = True
                    elif result is False:
                        rej = getattr(notifier, "_last_reject_reason", None)
                        if rej in ("throttled", "cooldown", "overflow", "duplicate"):
                            throttled_reason = rej
        except Exception:
            logger.warning("[HotPool] Qt 通知投递失败，将重试: %s", st.code, exc_info=True)
        alert["name"] = stock_name
        if not delivered and throttled_reason is not None:
            alert["notification_suppressed"] = f"rate_limited:{throttled_reason}"
            alert["notification_delivered"] = None
            alert["notification_delivery_state"] = "suppressed"
            return
        alert["notification_delivered"] = delivered
        alert["notification_delivery_state"] = "accepted" if delivered else (
            "unknown" if alert.get("callback_acceptance_unknown") else "not_accepted")
        delay = 5.0
        if not delivered and alert.get("callback_acceptance_unknown"):
            attempts = int(alert.get("notification_unknown_attempts") or 0) + 1
            alert["notification_unknown_attempts"] = attempts
            delay = min(300.0, 30.0 * (2 ** min(attempts - 1, 4)))
        alert["notification_retry_after"] = time.time() + delay
        if delivered:
            _record_fact_spool()
            if not hasattr(self, "_alert_deliver_cooldown_ts"):
                self._alert_deliver_cooldown_ts = {}
            if not hasattr(self, "_rearm_deliver_count_by_code"):
                self._rearm_deliver_count_by_code = {}
            self._alert_deliver_cooldown_ts[(st.code, transition)] = alert_ts
            if transition == "REARMED":
                self._rearm_deliver_count_by_code[st.code] = (
                    int(self._rearm_deliver_count_by_code.get(st.code, 0)) + 1
                )
            if is_shape:
                self._uncertain_callback_keys.discard(shape_key)
            if transition == "OPEN_LOW_VWAP_CONFIRMED":
                self._emitted_alert_keys.add((
                    alert.get("trade_date", st.trade_date),
                    st.code,
                    "OPEN_LOW_VWAP_CONFIRMED",
                    str(alert.get("pulse_id") or "0"),
                ))
            elif alert.get("merged_open_low_vwap") is True:
                self._emitted_alert_keys.add((
                    alert.get("trade_date", st.trade_date),
                    st.code,
                    "OPEN_LOW_VWAP_CONFIRMED",
                    "0",
                ))


    def _seat_is_current(self, st: StockSeatState, event_ts: float) -> bool:
        return (st.evidence.get("freshness") not in ("stale", "awaiting_quote", "warming_up")
                and not (st.seat == "CORE_LEADER" and st.evidence.get("sector_freshness") == "unavailable")
                and (st.last_valid_ts <= 0.0 or abs(event_ts - st.last_valid_ts) <= 60.0))

    def _allocate_seat(self, seat, capacity, event_ts, contenders):
        incumbents = [s for s in self.seats.values() if s.seat == seat and self._seat_is_current(s, event_ts)]
        existing = {s.code for s in incumbents}
        requests = {s.code: (s, reason, px, pulse) for s, reason, px, pulse in contenders}
        ranked = incumbents + [item[0] for code, item in requests.items() if code not in existing]
        def rank(st):
            score = st.evidence.get("seat_scores", {}).get(seat, st.watch_score)
            return (score + (self.config.seat_switch_margin if st.code in existing else 0),
                    st.code in existing, st.code)
        ranked.sort(key=rank, reverse=True)
        selected = {s.code for s in ranked[:max(0, capacity)]}
        reason = "trend_capacity_exceeded_eviction" if seat == "TREND_WATCH" else "bottom_capacity_exceeded_eviction"
        for st in incumbents:
            if st.code not in selected:
                self._evict_stock(st, event_ts, reason, st.price or st.peak_price)
        for code, (st, entry_reason, px, pulse) in requests.items():
            if code in selected:
                self._transition_seat(st, seat, event_ts, entry_reason, px, pulse)
                st.evidence["admission_status"] = "admitted"
                if seat == "TREND_WATCH" and not st.first_10v_reclaim_ts:
                    st.first_10v_reclaim_ts = event_ts
            else:
                st.evidence["admission_status"] = "capacity_wait"

    def _update_tracking_reserve(self, event_ts):
        """排名让位不等于结构失效；候补只延续已真实发现、仍有新鲜承接的历史。"""
        eligible = []
        day = time.strftime("%Y-%m-%d", time.localtime(event_ts))
        for st in self.seats.values():
            if not self._seat_is_current(st, event_ts):
                continue  # 陈旧留存不占今日有效候补名额，UI明确标记待更新。
            st.evidence["tracking_reserve"] = False
            quote_ts = _finite(st.evidence.get("last_quote_ts"))
            if (st.evidence.get("freshness") != "same_day" or st.trade_date != day
                    or quote_ts <= 0 or abs(event_ts - quote_ts) > 60):
                continue
            strength = st.evidence.get("structure_strength") or {}
            supported = strength.get("qualified") or (
                strength.get("stage") == "TREND_RETEST"
                and strength.get("reason") == "retest_observation_only")
            if (st.seat == "EVICTED" and "capacity_exceeded" in st.eviction_reason
                    and st.first_observed_ts > 0 and st.evidence.get("ever_ranked") and supported):
                eligible.append(st)
        eligible.sort(key=lambda st: ((st.evidence.get("structure_strength") or {}).get("score", 0),
                                      st.first_observed_ts, st.code), reverse=True)
        for st in eligible[:max(0, self.config.max_tracking_reserve)]:
            st.evidence["tracking_reserve"] = True
            st.evidence["tracking_score"] = st.evidence.get("seat_scores", {}).get("TREND_WATCH", st.watch_score)
            quote_ts = st.evidence.get("last_quote_ts", 0)
            if quote_ts > st.evidence.get("reserve_counted_quote_ts", 0):
                st.evidence["tracking_reserve_bars"] = st.evidence.get("tracking_reserve_bars", 0) + 1
                st.evidence["reserve_counted_quote_ts"] = quote_ts

    def _enforce_seat_capacities(self, event_ts: float, admissions=None) -> None:
        """强制执行四席位容量上限（去弱留强动态换血）。"""
        # 1. 核心领涨席容量控制
        core_seats = [s for s in self.seats.values() if s.seat == "CORE_LEADER" and self._seat_is_current(s, event_ts)]
        if len(core_seats) > self.config.max_core_leaders:
            core_seats.sort(key=lambda s: s.watch_score, reverse=True)
            for demoted in core_seats[self.config.max_core_leaders:]:
                self._transition_seat(
                    demoted,
                    "TREND_WATCH",
                    event_ts,
                    "core_capacity_exceeded_demotion",
                    demoted.price or demoted.peak_price,
                )

        admissions = admissions or {}
        self._allocate_seat("TREND_WATCH", self.config.max_trend_watch, event_ts, admissions.get("TREND_WATCH", []))
        self._allocate_seat("BOTTOM_WATCH", self.config.max_bottom_watch, event_ts, admissions.get("BOTTOM_WATCH", []))

    def _consume_delayed_budget(
        self,
        trade_date: str,
        event_ts: float,
        quotes_map: Dict[str, Dict[str, Any]],
        daily_ctx_getter: Callable[[str, str], Dict[str, Any]],
    ) -> None:
        """当全局激活预算存在空额时，消费延时队列中等待的候选股票。"""
        self.budget_delayed_queue = [c for c in self.budget_delayed_queue if c not in self.candidates]
        if not self.budget_delayed_queue or self.intraday_activated_count >= self.config.global_intraday_budget:
            return

        pending = []
        for c in self.budget_delayed_queue:
            if c in self.candidates:
                continue
            q = quotes_map.get(c)
            if (not q or not quote_is_fresh(q, event_ts)
                    or self.intraday_activated_count >= self.config.global_intraday_budget
                    or getattr(self, "_frame_activation_remaining", self.config.intraday_activation_budget) <= 0):
                pending.append(c)
                continue
            sectors = self.sector_engine.get_stock_sectors(c)
            pulses = [self.sector_engine.pulses.get(s[0]) for s in sectors]
            pulse = next((p for p in pulses if p is not None and p.is_confirmed), None)
            daily = daily_ctx_getter(c, trade_date) or {}
            v10 = _finite(daily.get("vwap10"))
            dist = (_finite(q.get("price") or q.get("trade") or q.get("close")) / v10 - 1) * 100 if v10 > 0 else float("nan")
            if pulse is None or not (any(m["code"] == c for m in pulse.active_members)
                                     or self.config.underwater_min_depth <= dist <= self.config.underwater_max_depth):
                pending.append(c)
                continue
            act = CandidateActivation(
                code=c,
                trade_date=trade_date,
                ts=event_ts,
                source="delayed_budget_activation",
                reason="delayed_budget_consumed",
                sector=pulse.sector_key,
                evidence_ids={"delayed": True},
                candidate_activated_ts=event_ts,
            )
            self.candidates[c] = act
            self.intraday_activated_count += 1
            self._intraday_activated_codes.add(c)
            self._frame_activation_remaining = getattr(self, "_frame_activation_remaining", self.config.intraday_activation_budget) - 1
        self.budget_delayed_queue = pending

    # -----------------------------------------------------------------
    # 序列化与反序列化
    # -----------------------------------------------------------------
    def create_ui_snapshot(self) -> 'HotPoolState':
        """
        🚀 [PERF-P0] 为 UI 渲染创建极速轻量快照（微秒级、零深拷贝浪费）。
        仅浅解耦拷贝 UI 看板与梯度热榜必需的席位、候选池、板块脉冲与事件日志。
        彻底消除每秒对全市场 5581 股票历史 Tick 窗口的核弹级 deepcopy！
        """
        lock_ctx = self._state_lock.read_lock() if hasattr(self._state_lock, "read_lock") else self._state_lock
        with lock_ctx:
            snap = HotPoolState.__new__(HotPoolState)
            snap._state_lock = SnapshotLock()
            snap._ui_file_signature = getattr(self, "_ui_file_signature", None)
            snap.config = self.config
            snap.sector_engine = SectorPulseEngine(config=self.config)
            snap.sector_engine.pulses = dict(self.sector_engine.pulses)
            snap.sector_engine._price_windows = {}

            snap.current_trade_date = self.current_trade_date
            snap.last_valid_ts = self.last_valid_ts
            snap.intraday_activated_count = self.intraday_activated_count
            snap._intraday_activated_codes = set(self._intraday_activated_codes)
            snap.budget_delayed_queue = list(self.budget_delayed_queue)
            snap.budget_delayed_count = self.budget_delayed_count

            snap.candidates = dict(self.candidates)
            snap.seats = dict(self.seats)
            snap.evicted_history = dict(self.evicted_history)
            snap.events_log = list(self.events_log[-300:]) if self.events_log else []
            snap.alerts_log = list(self.alerts_log[-300:]) if self.alerts_log else []
            snap._emitted_alert_keys = set(self._emitted_alert_keys)
            snap._uncertain_callback_keys = set(self._uncertain_callback_keys)
            snap.prime_leader_by_sector = dict(self.prime_leader_by_sector)

            snap.market_evidence = dict(self.market_evidence)
            snap.frame_diagnostics = dict(self.frame_diagnostics)
            snap.observation_history = dict(self.observation_history)
            snap.history_diagnostics = dict(self.history_diagnostics)
            snap.quote_volume_windows = {}
            snap.local_turnover_state = {}
            snap.quote_volume_references = {}
            snap.premarket_seed_completed = self.premarket_seed_completed
            snap._recovery_warmup_until = getattr(self, "_recovery_warmup_until", 0.0)
            snap._recovery_needs_warmup = getattr(self, "_recovery_needs_warmup", False)
            snap.notifications_enabled = getattr(self, "notifications_enabled", True)
            snap.alert_callback = getattr(self, "alert_callback", None)
            snap.budget_delay_ms = getattr(self, "budget_delay_ms", 0.0)
            snap._frame_alerts = None
            return snap

    @_state_locked
    def to_dict(self) -> Dict[str, Any]:
        """Return a detached public snapshot; background encoding uses the lock directly."""
        return copy.deepcopy(self._snapshot_dict())

    def _snapshot_dict(self) -> Dict[str, Any]:
        """Borrow values under the owner lock or a validated SnapshotLock epoch."""
        active_codes = set(self.seats.keys()) | set(self.candidates.keys()) | set(self._intraday_activated_codes)
        return {
            "current_trade_date": self.current_trade_date,
            "last_valid_ts": self.last_valid_ts,
            "intraday_activated_count": self.intraday_activated_count,
            "intraday_activated_codes": sorted(self._intraday_activated_codes),
            "budget_semantics": "daily_unique_activations",
            "budget_delayed_queue": list(self.budget_delayed_queue),
            "budget_delayed_count": self.budget_delayed_count,
            "candidates": {c: vars(ca) for c, ca in self.candidates.items()},
            "seats": {c: vars(st) for c, st in self.seats.items()},
            "evicted_history": self.evicted_history,
            "events_log": self.events_log[-500:],
            "alerts_log": self.alerts_log[-300:],
            "emitted_alert_keys": sorted(self._emitted_alert_keys),
            "uncertain_callback_keys": sorted(self._uncertain_callback_keys),
            "prime_leader_by_sector": dict(self.prime_leader_by_sector),
            "pulses": {k: vars(p) for k, p in self.sector_engine.pulses.items()},
            "price_windows": {c: list(self.sector_engine._price_windows[c]) for c in active_codes if c in self.sector_engine._price_windows},
            "market_evidence": dict(self.market_evidence),
            "frame_diagnostics": dict(self.frame_diagnostics),
            "observation_history": self.observation_history,
            "history_diagnostics": dict(self.history_diagnostics),
            "quote_volume_windows": {c: list(self.quote_volume_windows[c]) for c in active_codes if c in self.quote_volume_windows},
            "local_turnover_state": {c: dict(v) for c, v in self.local_turnover_state.items()},
            "quote_volume_references": {c: list(self.quote_volume_references[c]) for c in active_codes if c in self.quote_volume_references},
            "premarket_seed_completed": self.premarket_seed_completed,
            "recovery_warmup_until": self._recovery_warmup_until,
            "recovery_needs_warmup": self._recovery_needs_warmup,
            "config": asdict(self.config),
        }

    @classmethod
    def from_ui_dict(cls, data: Dict[str, Any]) -> HotPoolState:
        """从字典极速恢复 UI 展示快照（耗时由 2 秒压至数十毫秒，消除 UI 线程停顿）。"""
        cfg_data = data.get("config") or {}
        cfg = HotPoolProvisionalConfig(**{k: v for k, v in cfg_data.items() if k in HotPoolProvisionalConfig.__dataclass_fields__})
        instance = cls(config=cfg)
        instance.current_trade_date = data.get("current_trade_date", "")
        instance.last_valid_ts = data.get("last_valid_ts", 0.0)
        instance.intraday_activated_count = int(data.get("intraday_activated_count", 0))
        for c, ca_d in (data.get("candidates") or {}).items():
            instance.candidates[c] = CandidateActivation.from_dict(ca_d)
        for c, st_d in (data.get("seats") or {}).items():
            instance.seats[c] = StockSeatState.from_dict(st_d)
        instance.evicted_history = data.get("evicted_history") or {}
        instance.events_log = list(data.get("events_log") or [])[-300:]
        instance.alerts_log = list(data.get("alerts_log") or [])[-300:]
        instance.prime_leader_by_sector = dict(data.get("prime_leader_by_sector") or {})
        instance.market_evidence = dict(data.get("market_evidence") or {})
        instance.frame_diagnostics = dict(data.get("frame_diagnostics") or {})
        instance.observation_history = data.get("observation_history") or {}
        instance.history_diagnostics = dict(data.get("history_diagnostics") or {})
        instance.premarket_seed_completed = bool(data.get("premarket_seed_completed", False))
        return instance

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> HotPoolState:
        """从字典恢复全量状态（直接接管反序列化对象，避免重复全量 deepcopy）。"""
        cfg_data = data.get("config") or {}
        cfg = HotPoolProvisionalConfig(**{k: v for k, v in cfg_data.items() if k in HotPoolProvisionalConfig.__dataclass_fields__})
        instance = cls(config=cfg)
        instance.current_trade_date = data.get("current_trade_date", "")
        instance.last_valid_ts = data.get("last_valid_ts", 0.0)
        instance.intraday_activated_count = int(data.get("intraday_activated_count", 0))
        sources = {"intraday_sector_pulse", "delayed_budget_activation"}
        instance._intraday_activated_codes = set(data.get("intraday_activated_codes") or [
            c for c, ca in (data.get("candidates") or {}).items() if ca.get("source") in sources])
        instance.intraday_activated_count = max(instance.intraday_activated_count, len(instance._intraday_activated_codes))
        instance.budget_delayed_queue = list(data.get("budget_delayed_queue") or [])
        instance.budget_delayed_count = int(data.get("budget_delayed_count", 0))

        for c, ca_d in (data.get("candidates") or {}).items():
            instance.candidates[c] = CandidateActivation.from_dict(ca_d)
        for c, st_d in (data.get("seats") or {}).items():
            instance.seats[c] = StockSeatState.from_dict(st_d)
        instance.evicted_history = data.get("evicted_history") or {}
        instance.events_log = list(data.get("events_log") or [])[-500:]
        instance.alerts_log = list(data.get("alerts_log") or [])[-300:]
        instance.prime_leader_by_sector = dict(data.get("prime_leader_by_sector") or {})
        instance.market_evidence = dict(data.get("market_evidence") or {})
        instance.frame_diagnostics = dict(data.get("frame_diagnostics") or {})
        instance.observation_history = data.get("observation_history") or {}
        instance.local_turnover_state = data.get("local_turnover_state") or {}
        instance.history_diagnostics = dict(data.get("history_diagnostics") or {})
        instance.quote_volume_windows = {code: [tuple(p) for p in rows]
            for code, rows in (data.get("quote_volume_windows") or {}).items()}
        instance.quote_volume_references = data.get("quote_volume_references") or {}
        instance.premarket_seed_completed = bool(data.get("premarket_seed_completed", any(
            ca.source == "premarket_seed" for ca in instance.candidates.values())))
        instance.sector_engine._price_windows = data.get("price_windows") or {}
        instance._recovery_warmup_until = float(data.get("recovery_warmup_until") or 0.0)
        instance._recovery_needs_warmup = bool(data.get("recovery_needs_warmup", False))
        if "price_windows" not in data:
            instance._recovery_warmup_until = instance.last_valid_ts + instance.config.pulse_window_sec
            instance._recovery_needs_warmup = True
        instance._emitted_alert_keys.update(tuple(k) for k in data.get("emitted_alert_keys", []))
        instance._uncertain_callback_keys.update(tuple(k) for k in data.get("uncertain_callback_keys", []))

        # 恢复已发提示 key（保留原始 pulse_id，闭环去重幂等）
        for al in instance.alerts_log:
            pid = str(al.get("pulse_id") or "0")
            tr = al.get("transition", "")
            td = al.get("trade_date", "")
            cd = al.get("code", "")
            if al.get("callback_acceptance_unknown") and al.get("notification_delivered") is not True and (tr == "OPEN_LOW_VWAP_CONFIRMED" or al.get("merged_open_low_vwap") is True):
                instance._uncertain_callback_keys.add((td, cd, "OPEN_LOW_VWAP_CONFIRMED", pid if tr == "OPEN_LOW_VWAP_CONFIRMED" else "0"))
            if tr == "OPEN_LOW_VWAP_CONFIRMED":
                if al.get("notification_delivered") is True:
                    instance._emitted_alert_keys.add((td, cd, tr, pid))
            else:
                instance._emitted_alert_keys.add((td, cd, tr, pid))
                if al.get("merged_open_low_vwap") is True and al.get("notification_delivered") is True:
                    instance._emitted_alert_keys.add((td, cd, "OPEN_LOW_VWAP_CONFIRMED", "0"))

        # 恢复板块脉冲
        for k, p_d in (data.get("pulses") or {}).items():
            instance.sector_engine.pulses[k] = SectorPulse.from_dict(p_d)

        # 从当日已投递历史重建 REARMED 冷却计数，防止重启后重复播报
        cur_td = instance.current_trade_date or max(
            (str(al.get("trade_date") or "") for al in instance.alerts_log),
            default="",
        )
        instance._noisy_alert_trade_date = cur_td
        for al in instance.alerts_log:
            if (not cur_td or al.get("trade_date") == cur_td) and al.get("notification_delivered") is True:
                tr = str(al.get("transition") or "")
                cd = str(al.get("code") or "")
                ts_al = _finite(al.get("ts"))
                if cd and tr in ("REARMED", "LEADER_SWITCH"):
                    prev_ts = instance._alert_deliver_cooldown_ts.get((cd, tr), 0.0)
                    if ts_al > prev_ts:
                        instance._alert_deliver_cooldown_ts[(cd, tr)] = ts_al
                if cd and tr == "REARMED":
                    instance._rearm_deliver_count_by_code[cd] = (
                        instance._rearm_deliver_count_by_code.get(cd, 0) + 1
                    )

        return instance


# =====================================================================
# 6. 跨进程原子持久化与开盘恢复工具函数
# =====================================================================

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError

_hot_pool_writer_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="HotPoolAsyncWriter")


_last_save_future = None
_SAVE_DISPATCH_LOCK = threading.RLock()
_pending_hot_pool_saves = {}
_IO_CACHE_LOCK = threading.RLock()
_LAST_WRITTEN_META: Dict[str, Tuple[float, int, int]] = {}  # final_path -> (last_valid_ts, mtime_ns, size)
_LOADED_HOT_POOL_CACHE = {}  # identity -> (file signature, immutable JSON bytes, UI projection)
_LAST_WRITTEN_DIGEST = {}
_LAST_COMMITTED_SNAPSHOT_SIG = {}  # (norm_target_dir, day, is_test) -> (content_digest, manifest_sig, cp_sig, ui_sig, revision)
_LOCAL_MIRROR_INTERVAL_S = 30 * 60.0
_LAST_LOCAL_MIRROR_TS: Dict[Tuple[str, str], float] = {}
_CLOSED_MIRROR_REVISION: Dict[Tuple[str, str], str] = {}
_ACTIVE_RAM_LOCAL_PAIRS: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
_FORCE_LOCAL_MIRROR = False
_TEST_ALLOW_RAMDISK_MIRROR = False
# The worker can spend up to 30 seconds on one request.
HOT_POOL_SHUTDOWN_TIMEOUT = 35.0


def clear_loaded_hot_pool_cache() -> int:
    """盘后清空已加载的热池快照内存投影缓存，释放常驻内存。"""
    with _IO_CACHE_LOCK:
        cleared = len(_LOADED_HOT_POOL_CACHE)
        _LOADED_HOT_POOL_CACHE.clear()
        return cleared


def _stat_sig(path: str) -> Optional[Tuple[int, int, int]]:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _capture_committed_manifest_sig(
    target_dir: str,
    day: str,
    content_digest: str,
    fallback_revision: Optional[str] = None,
) -> Optional[Tuple[str, Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int], Optional[str]]]:
    manifest_path = os.path.join(target_dir, f"hot_pool_{day}.json")
    manifest_sig = _stat_sig(manifest_path)
    if manifest_sig is None:
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception:
        return None
    cp_name = manifest.get("checkpoint")
    ui_name = manifest.get("ui")
    if not isinstance(cp_name, str) or not isinstance(ui_name, str):
        return None
    if os.path.basename(cp_name) != cp_name or os.path.basename(ui_name) != ui_name:
        return None
    cp_sig = _stat_sig(os.path.join(target_dir, cp_name))
    ui_sig = _stat_sig(os.path.join(target_dir, ui_name))
    if cp_sig is None or ui_sig is None:
        return None
    revision = manifest.get("snapshot_revision") or fallback_revision
    return (content_digest, manifest_sig, cp_sig, ui_sig, revision)


def _verify_committed_manifest_files(target_dir: str, day: str, expected_tuple) -> bool:
    try:
        expected_digest, expected_manifest_sig, expected_cp_sig, expected_ui_sig, expected_rev = expected_tuple
    except (TypeError, ValueError):
        return False
    if not (expected_manifest_sig and expected_cp_sig and expected_ui_sig):
        return False
    manifest_path = os.path.join(target_dir, f"hot_pool_{day}.json")
    if _stat_sig(manifest_path) != expected_manifest_sig:
        return False
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception:
        return False
    if expected_rev and manifest.get("snapshot_revision") != expected_rev:
        return False
    if manifest.get("content_digest") is not None and manifest.get("content_digest") != expected_digest:
        return False
    cp_name = manifest.get("checkpoint")
    ui_name = manifest.get("ui")
    if not isinstance(cp_name, str) or not isinstance(ui_name, str):
        return False
    if os.path.basename(cp_name) != cp_name or os.path.basename(ui_name) != ui_name:
        return False
    if _stat_sig(os.path.join(target_dir, cp_name)) != expected_cp_sig:
        return False
    if _stat_sig(os.path.join(target_dir, ui_name)) != expected_ui_sig:
        return False
    return True


def _extract_last_valid_ts_fast(path: str) -> float:
    return _extract_snapshot_order_fast(path)[0]


def _extract_snapshot_order_fast(path: str) -> Tuple[float, int]:
    """极速提取磁盘快照的 last_valid_ts（只读头部 512 字节，避免全量解析几十 MB JSON）。"""
    import re
    with open(path, "r", encoding="utf-8") as f:
        head = f.read(512)
    m = re.search(r'"last_valid_ts"\s*:\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)', head)
    if m:
        captured = re.search(r'"snapshot_captured_ns"\s*:\s*([0-9]+)', head)
        return _finite(m.group(1)), int(captured.group(1)) if captured else 0
    with open(path, "r", encoding="utf-8") as f:
        previous = json.load(f)
    return _finite(previous.get("last_valid_ts")), int(previous.get("snapshot_captured_ns") or 0)


def save_hot_pool_state_async(
    state: HotPoolState,
    log_dir: Optional[str] = None,
    ramdisk_dir: Optional[str] = None,
) -> None:
    """Keep one latest state per destination; a busy writer never drops the final update."""
    global _last_save_future
    try:
        day = state.current_trade_date or time.strftime("%Y-%m-%d")
        target_dir = hot_pool_state_dir(log_dir, ramdisk_dir)
        if target_dir is None:
            return
        with _SAVE_DISPATCH_LOCK:
            _pending_hot_pool_saves[(target_dir, day)] = (state, log_dir, ramdisk_dir)
            if _last_save_future is None or _last_save_future.done():
                _last_save_future = _hot_pool_writer_executor.submit(_drain_hot_pool_saves)
                _last_save_future.add_done_callback(_continue_hot_pool_saves)
    except Exception as exc:
        logger.warning("[HotPool] save dispatch failed; pending state retained: %s", exc)


def _encode_hot_pool_state(state):
    """Legacy string API; production saves use the isolated codec process."""
    from ats.snapshot_codec import freeze_state, thaw
    frozen, codec, metrics = freeze_state(state)
    state._snapshot_metrics = metrics
    data = thaw(frozen, codec)
    data.update(environment="test" if _is_running_pytest() else "production", schema_version=2)
    return (data["current_trade_date"] or time.strftime("%Y-%m-%d"),
            json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            _finite(data["last_valid_ts"]))


def _resolve_hot_pool_dirs(
    log_dir: Optional[str] = None,
    ramdisk_dir: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """返回 (主写入目录, 本地持久目录)：生产环境下盘中主写 RAMDisk，本地作为 30 分钟/收盘持久化镜像。"""
    local_dir = hot_pool_state_dir(log_dir, ramdisk_dir)
    if local_dir is None:
        return None, None
    if ramdisk_dir is not None:
        return local_dir, local_dir
    if not _is_running_pytest() or _TEST_ALLOW_RAMDISK_MIRROR:
        try:
            from ramdisk_governor import is_ramdisk_degraded
            if is_ramdisk_degraded():
                return local_dir, local_dir
        except Exception:
            pass
        try:
            from ats.fusion.shadow_io import ram_directory
            ram_dir = ram_directory(local_dir)
            if ram_dir and os.path.normcase(os.path.abspath(ram_dir)) != os.path.normcase(os.path.abspath(local_dir)):
                return os.path.abspath(ram_dir), local_dir
        except Exception:
            pass
    return local_dir, local_dir


def _mirror_hot_pool_to_local(ram_dir: str, local_dir: str, day: str) -> bool:
    """将 RAMDisk 上已落盘的压缩检查点无重编码原子镜像到本地 SSD 目录。"""
    import shutil
    from ats.persistence_lock import directory_write_lock, replace_with_retry
    from ats.snapshot_codec import snapshot_order

    base = f"hot_pool_{day}"
    ram_manifest_path = os.path.join(ram_dir, base + ".json")
    if not os.path.exists(ram_manifest_path):
        return False
    local_manifest_path = os.path.join(local_dir, base + ".json")
    cp_tmp = ui_tmp = manifest_tmp = None
    try:
        # Hold the source generation stable while copying its two slot files.
        with directory_write_lock(ram_dir), directory_write_lock(local_dir):
            with open(ram_manifest_path, "r", encoding="utf-8") as f:
                ram_manifest = json.load(f)
            if not _slot_names_exist(ram_dir, ram_manifest):
                return False
            ram_cp = os.path.join(ram_dir, os.path.basename(ram_manifest["checkpoint"]))
            ram_ui = os.path.join(ram_dir, os.path.basename(ram_manifest["ui"]))
            cold_name = ram_manifest.get("cold_history")
            ram_cold = (
                os.path.join(ram_dir, os.path.basename(cold_name))
                if isinstance(cold_name, str) and cold_name and os.path.basename(cold_name) == cold_name
                else None
            )
            local_slot = 0
            local_manifest_prev = {}
            if os.path.exists(local_manifest_path):
                try:
                    with open(local_manifest_path, "r", encoding="utf-8") as f:
                        local_manifest_prev = json.load(f)
                    local_slot = 0 if local_manifest_prev.get("slot") == 1 else 1
                    if (
                        local_manifest_prev.get("snapshot_revision") == ram_manifest.get("snapshot_revision")
                        and _slot_names_exist(local_dir, local_manifest_prev)
                    ):
                        return True
                    if snapshot_order(local_manifest_prev) > snapshot_order(ram_manifest):
                        return local_manifest_prev.get("schema_version") != 3 or _slot_names_exist(local_dir, local_manifest_prev)
                except (OSError, ValueError, TypeError, AttributeError):
                    local_manifest_prev = {}

            # RAMDisk and SSD can have different active slots after local recovery.
            cp_ext = ".json.zst" if ram_cp.endswith(".zst") else ".json.gz"
            ui_ext = ".json.zst" if ram_ui.endswith(".zst") else ".json.gz"
            ram_manifest.update(
                slot=local_slot,
                checkpoint=f"{base}.checkpoint.{local_slot}{cp_ext}",
                ui=f"{base}.ui.{local_slot}{ui_ext}",
            )
            if ram_cold and os.path.isfile(ram_cold):
                local_cold = os.path.join(local_dir, cold_name)
                need_cold = (
                    not os.path.isfile(local_cold)
                    or local_manifest_prev.get("cold_history_digest") != ram_manifest.get("cold_history_digest")
                    or os.path.getsize(local_cold) != os.path.getsize(ram_cold)
                )
                if need_cold:
                    fd_c, cold_tmp = tempfile.mkstemp(prefix=".hp-cold-", dir=local_dir)
                    try:
                        with os.fdopen(fd_c, "wb") as dst, open(ram_cold, "rb") as src:
                            shutil.copyfileobj(src, dst)
                            dst.flush()
                            os.fsync(dst.fileno())
                        replace_with_retry(cold_tmp, local_cold)
                        cold_tmp = None
                    finally:
                        if cold_tmp and os.path.exists(cold_tmp):
                            try:
                                os.unlink(cold_tmp)
                            except OSError:
                                pass
            fd, cp_tmp = tempfile.mkstemp(prefix=".hp-cp-", dir=local_dir)
            with os.fdopen(fd, "wb") as dst, open(ram_cp, "rb") as src:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            replace_with_retry(cp_tmp, os.path.join(local_dir, ram_manifest["checkpoint"]))
            cp_tmp = None

            fd, ui_tmp = tempfile.mkstemp(prefix=".hp-ui-", dir=local_dir)
            with os.fdopen(fd, "wb") as dst, open(ram_ui, "rb") as src:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            replace_with_retry(ui_tmp, os.path.join(local_dir, ram_manifest["ui"]))
            ui_tmp = None

            fd, manifest_tmp = tempfile.mkstemp(prefix=".hp-mf-", dir=local_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(ram_manifest, f, ensure_ascii=False, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            replace_with_retry(manifest_tmp, local_manifest_path)
            manifest_tmp = None
        return True
    except Exception as exc:
        logger.warning("[HotPool] RAMDisk 镜像到本地目录失败 %s: %s", local_dir, exc)
        return False
    finally:
        for leftover in (cp_tmp, ui_tmp, manifest_tmp):
            if leftover and os.path.exists(leftover):
                try:
                    os.unlink(leftover)
                except OSError:
                    pass


def _slot_names_exist(directory: str, manifest: dict) -> bool:
    cp_name = manifest.get("checkpoint")
    ui_name = manifest.get("ui")
    ok = (
        isinstance(cp_name, str)
        and isinstance(ui_name, str)
        and os.path.exists(os.path.join(directory, os.path.basename(cp_name)))
        and os.path.exists(os.path.join(directory, os.path.basename(ui_name)))
    )
    if not ok:
        return False
    cold_name = manifest.get("cold_history")
    if cold_name:
        if not isinstance(cold_name, str) or os.path.basename(cold_name) != cold_name:
            return False
        if not os.path.exists(os.path.join(directory, cold_name)):
            return False
    return True


def _should_mirror_to_local(local_dir: str, day: str, revision: Optional[str], force: bool) -> bool:
    pair_key = (os.path.normcase(os.path.abspath(local_dir)), day)
    if force or _FORCE_LOCAL_MIRROR:
        return True
    try:
        from ats.archive_policy import archive_window
        window, _ = archive_window()
    except Exception:
        window = None
    if window == "close":
        if revision and _CLOSED_MIRROR_REVISION.get(pair_key) == revision:
            return False
        return True
    now_mono = time.monotonic()
    last_ts = _LAST_LOCAL_MIRROR_TS.get(pair_key, 0.0)
    return (now_mono - last_ts) >= _LOCAL_MIRROR_INTERVAL_S


def _commit_hot_pool_snapshot(state, log_dir=None, ramdisk_dir=None, force_local_mirror: bool = False):
    from ats.snapshot_codec import freeze_state_parts, client
    target_dir, local_dir = _resolve_hot_pool_dirs(log_dir, ramdisk_dir)
    if target_dir is None:
        return False
    using_ramdisk = bool(local_dir and os.path.normcase(target_dir) != os.path.normcase(local_dir))
    os.makedirs(target_dir, exist_ok=True)
    captured_ns = time.time_ns()
    frozen, codec, metrics = freeze_state_parts(state)
    metrics["transport_codec"] = codec
    state._snapshot_metrics = metrics
    content_digest = (frozen.content_digest if hasattr(frozen, "content_digest") else
                      hashlib.blake2b(frozen, digest_size=16).hexdigest())
    day = state.current_trade_date or time.strftime("%Y-%m-%d")
    is_test = _is_running_pytest()
    norm_dir = os.path.normcase(os.path.abspath(target_dir))
    cache_key = (norm_dir, day, is_test)
    force_rewrite = False
    with _IO_CACHE_LOCK:
        prev_committed = _LAST_COMMITTED_SNAPSHOT_SIG.get(cache_key)
        if prev_committed is not None and prev_committed[0] == content_digest:
            if _verify_committed_manifest_files(target_dir, day, prev_committed):
                state._snapshot_metrics = dict(
                    metrics,
                    success=True,
                    unchanged=True,
                    skipped_worker_ipc=True,
                    content_digest=content_digest,
                    revision=prev_committed[4],
                    error_category="none",
                )
                if using_ramdisk:
                    pair_key = (os.path.normcase(os.path.abspath(local_dir)), day)
                    _ACTIVE_RAM_LOCAL_PAIRS[pair_key] = (target_dir, local_dir, day)
                    if _should_mirror_to_local(local_dir, day, prev_committed[4], force_local_mirror):
                        if _mirror_hot_pool_to_local(target_dir, local_dir, day):
                            _LAST_LOCAL_MIRROR_TS[pair_key] = time.monotonic()
                            if prev_committed[4]:
                                _CLOSED_MIRROR_REVISION[pair_key] = prev_committed[4]
                return True
            _LAST_COMMITTED_SNAPSHOT_SIG.pop(cache_key, None)
            force_rewrite = True
        elif prev_committed is not None:
            if not _verify_committed_manifest_files(target_dir, day, prev_committed):
                _LAST_COMMITTED_SNAPSHOT_SIG.pop(cache_key, None)
                force_rewrite = True
    result = client.request(frozen, codec, target_dir, is_test,
                            force_rewrite=force_rewrite, captured_ns=captured_ns)
    state._snapshot_metrics.update(result)
    if result.get("success") and result.get("nonfinite_count"):
        logger.warning("[HotPool] 快照包含 %s 个非有限数值，已保留为无效值；字段示例: %s",
                       result["nonfinite_count"], result.get("nonfinite_paths"))
    if result.get("success") and not (force_rewrite and result.get("unchanged")):
        sig = _capture_committed_manifest_sig(target_dir, day, content_digest, result.get("revision"))
        with _IO_CACHE_LOCK:
            if sig is not None and _verify_committed_manifest_files(target_dir, day, sig):
                _LAST_COMMITTED_SNAPSHOT_SIG[cache_key] = sig
            else:
                _LAST_COMMITTED_SNAPSHOT_SIG.pop(cache_key, None)
        if using_ramdisk:
            pair_key = (os.path.normcase(os.path.abspath(local_dir)), day)
            _ACTIVE_RAM_LOCAL_PAIRS[pair_key] = (target_dir, local_dir, day)
            rev = result.get("revision") or (sig[4] if sig else None)
            if _should_mirror_to_local(local_dir, day, rev, force_local_mirror):
                if _mirror_hot_pool_to_local(target_dir, local_dir, day):
                    _LAST_LOCAL_MIRROR_TS[pair_key] = time.monotonic()
                    if rev:
                        _CLOSED_MIRROR_REVISION[pair_key] = rev
    else:
        with _IO_CACHE_LOCK:
            _LAST_COMMITTED_SNAPSHOT_SIG.pop(cache_key, None)
        if not result.get("success"):
            logger.warning("[HotPool] 检查点未提交: %s", result.get("error", "unknown"))
            return False
    return bool(result.get("success"))


def _drain_hot_pool_saves():
    from ats.snapshot_codec import SnapshotBusy

    while True:
        with _SAVE_DISPATCH_LOCK:
            if not _pending_hot_pool_saves:
                return True
            key = next(iter(_pending_hot_pool_saves))
            job = _pending_hot_pool_saves.pop(key)
        try:
            state, log_dir, ramdisk_dir = job
            success = _commit_hot_pool_snapshot(state, log_dir, ramdisk_dir)
        except SnapshotBusy as exc:
            with _SAVE_DISPATCH_LOCK:
                _pending_hot_pool_saves.setdefault(key, job)
            logger.debug("[HotPool] 状态高频更新中，快照延迟落盘: %s", exc)
            return False
        except Exception:
            logger.exception("[HotPool] 后台快照写入失败")
            success = False
        if not success:
            with _SAVE_DISPATCH_LOCK:
                _pending_hot_pool_saves.setdefault(key, job)
            logger.warning("[HotPool] 待保存状态保留，等待重试或退出补写")
            return False


def _continue_hot_pool_saves(future):
    global _last_save_future
    if future.cancelled() or future.exception() is not None or not future.result():
        return
    with _SAVE_DISPATCH_LOCK:
        # Covers a new request arriving between the drain's last check and done().
        if _pending_hot_pool_saves and _last_save_future is future:
            _last_save_future = _hot_pool_writer_executor.submit(_drain_hot_pool_saves)
            _last_save_future.add_done_callback(_continue_hot_pool_saves)


def flush_hot_pool_saves(timeout=5.0, allow_spawn: bool = True):
    """Drain the latest pending state, including one retry after a failed write, and mirror RAMDisk to SSD on exit."""
    global _last_save_future, _FORCE_LOCAL_MIRROR
    deadline = time.monotonic() + timeout
    _FORCE_LOCAL_MIRROR = True
    try:
        drained_ok = False
        for _ in range(2):
            with _SAVE_DISPATCH_LOCK:
                if not allow_spawn and not is_snapshot_worker_alive():
                    if _last_save_future is None or _last_save_future.done():
                        _pending_hot_pool_saves.clear()
                        future = None
                    else:
                        future = _last_save_future
                else:
                    if _pending_hot_pool_saves and (_last_save_future is None or _last_save_future.done()):
                        _last_save_future = _hot_pool_writer_executor.submit(_drain_hot_pool_saves)
                        _last_save_future.add_done_callback(_continue_hot_pool_saves)
                    future = _last_save_future
            if future is None:
                drained_ok = True
                break
            try:
                success = future.result(timeout=max(0.0, deadline - time.monotonic()))
            except FutureTimeoutError:
                logger.warning("[HotPool] 退出等待后台检查点超时 (%.1f 秒)", timeout)
                return False
            except Exception:
                logger.exception("[HotPool] 退出等待后台检查点失败")
                return False
            with _SAVE_DISPATCH_LOCK:
                if success and not _pending_hot_pool_saves:
                    drained_ok = True
                    break
        if drained_ok:
            mirrors_confirmed = True
            for pair_key, (r_dir, l_dir, p_day) in list(_ACTIVE_RAM_LOCAL_PAIRS.items()):
                if _mirror_hot_pool_to_local(r_dir, l_dir, p_day):
                    _LAST_LOCAL_MIRROR_TS[pair_key] = time.monotonic()
                else:
                    mirrors_confirmed = False
            return mirrors_confirmed
        return False
    finally:
        _FORCE_LOCAL_MIRROR = False


def is_snapshot_worker_alive() -> bool:
    """Return True if the persistent snapshot worker subprocess is currently running."""
    from ats.snapshot_codec import client
    proc = getattr(client, "process", None)
    return proc is not None and proc.poll() is None


def save_hot_pool_shutdown_snapshot(state: HotPoolState, log_dir: Optional[str] = None) -> bool:
    """Commit a full local checkpoint when the exit drain or RAMDisk mirror fails."""
    from ats.snapshot_codec import commit_snapshot, freeze_state_parts, thaw

    local_dir = hot_pool_state_dir(log_dir)
    if local_dir is None:
        return False
    try:
        captured_ns = time.time_ns()
        frozen, codec, _ = freeze_state_parts(state)
        content_digest = (
            frozen.content_digest
            if hasattr(frozen, "content_digest")
            else hashlib.blake2b(frozen, digest_size=16).hexdigest()
        )
        data = thaw(frozen, codec)
        del frozen
        result = commit_snapshot(
            data,
            local_dir,
            _is_running_pytest(),
            content_digest=content_digest,
            captured_ns=captured_ns,
        )
        if not result.get("success"):
            logger.warning("[HotPool] 退出本地补写未提交: %s", result.get("error", "unknown"))
            return False
        return True
    except Exception:
        logger.exception("[HotPool] 退出本地补写失败")
        return False


def _do_save_hot_pool_state(
    data_dict: Dict[str, Any],
    log_dir: Optional[str] = None,
    ramdisk_dir: Optional[str] = None,
) -> bool:
    """后台执行紧凑 JSON 序列化与双通道原子落盘。"""
    day = data_dict.get("current_trade_date") or time.strftime("%Y-%m-%d")
    data_dict["environment"] = "test" if _is_running_pytest() else "production"
    data_dict["schema_version"] = 2
    last_ts = _finite(data_dict.get("last_valid_ts"))
    payload = json.dumps(data_dict, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return _write_hot_pool_payload(day, payload, log_dir, ramdisk_dir, last_valid_ts=last_ts)


def save_hot_pool_state(
    state: HotPoolState,
    log_dir: Optional[str] = None,
    ramdisk_dir: Optional[str] = None,
) -> bool:
    """跨进程原子持久化当前交易日热榜状态 (同步版本)。"""
    try:
        return _commit_hot_pool_snapshot(state, log_dir, ramdisk_dir)
    except Exception as exc:
        logger.warning("[HotPool] 检查点未提交: %s", exc)
        return False


_test_state_dir: Optional[str] = None
_pytest_state_root: Optional[str] = None


def _is_running_pytest() -> bool:
    import sys
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def hot_pool_state_dir(log_dir: Optional[str] = None, ramdisk_dir: Optional[str] = None) -> Optional[str]:
    """唯一权威目录；测试的所有显式入口只能落在临时沙箱。"""
    global _test_state_dir
    if _is_running_pytest():
        allowed = [os.path.abspath(tempfile.gettempdir()), os.path.realpath(tempfile.gettempdir())]
        if _pytest_state_root:
            allowed.extend([os.path.abspath(_pytest_state_root), os.path.realpath(_pytest_state_root)])
        for path in (log_dir, ramdisk_dir):
            if path:
                def within_allowed(resolved):
                    for root in allowed:
                        try:
                            if os.path.commonpath([resolved, root]).casefold() == root.casefold():
                                return True
                        except ValueError:
                            continue  # Windows 不同盘符不共享 commonpath。
                    return False
                safe = within_allowed(os.path.abspath(path))
                if safe:
                    safe = within_allowed(os.path.realpath(path))
                if not safe:
                    if os.path.splitdrive(os.path.abspath(path))[0].casefold() == "g:":
                        logger.warning("[HotPool] 拒绝测试访问生产 G 盘: %s", path)
                    else:
                        logger.warning("[HotPool] 拒绝测试访问非沙箱目录: %s", path)
                    return None
        if not log_dir and not ramdisk_dir:
            if _test_state_dir is None:
                _test_state_dir = tempfile.mkdtemp(prefix="ats_hot_pool_", dir=_pytest_state_root)
            return _test_state_dir
    return os.path.abspath(log_dir or ramdisk_dir or os.path.join(_app_root(), "logs", "fusion_shadow"))


def _write_hot_pool_payload(
    day: str,
    payload: str,
    log_dir: Optional[str] = None,
    ramdisk_dir: Optional[str] = None,
    last_valid_ts: Optional[float] = None,
) -> bool:
    target_dir = hot_pool_state_dir(log_dir, ramdisk_dir)
    if target_dir is None:
        return False
    tmp_path = None
    try:
        if last_valid_ts is None:
            data = json.loads(payload)
            data["environment"] = "test" if _is_running_pytest() else "production"
            data["schema_version"] = 2
            last_valid_ts = _finite(data.get("last_valid_ts"))
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        os.makedirs(target_dir, exist_ok=True)
        final_path = os.path.join(target_dir, f"hot_pool_{day}.json")
        import hashlib
        digest = hashlib.blake2b(payload.encode("utf-8"), digest_size=16).digest()
        if not _HAS_PERSIST_LOCK:
            logger.error("[HotPool] 缺少持久化锁，拒绝非原子降级写入")
            return False
        with directory_write_lock(target_dir):
            if os.path.exists(final_path):
                try:
                    st = os.stat(final_path)
                    with _IO_CACHE_LOCK:
                        prev_meta = _LAST_WRITTEN_META.get(final_path)
                        previous_digest = _LAST_WRITTEN_DIGEST.get(final_path)
                    if prev_meta is not None and prev_meta[1] == st.st_mtime_ns and prev_meta[2] == st.st_size:
                        prev_ts = prev_meta[0]
                        if previous_digest == digest:
                            return True
                    else:
                        prev_ts = _extract_last_valid_ts_fast(final_path)
                    if prev_ts > last_valid_ts:
                        return False
                except (OSError, ValueError):
                    logger.warning("[HotPool] 将以完整快照替换损坏状态: %s", final_path)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target_dir,
                                             prefix=f"hot_pool_{day}.", suffix=".tmp", delete=False) as f:
                tmp_path = f.name
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            replace_with_retry(tmp_path, final_path)
            tmp_path = None
            try:
                st = os.stat(final_path)
                with _IO_CACHE_LOCK:
                    _LAST_WRITTEN_META[final_path] = (last_valid_ts, st.st_mtime_ns, st.st_size)
                    _LAST_WRITTEN_DIGEST[final_path] = digest
            except OSError:
                pass
        return True
    except Exception as exc:
        logger.warning("[HotPool] 保存状态失败 %s: %s", target_dir, exc)
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                logger.warning("[HotPool] 临时快照清理失败: %s", tmp_path)


def load_hot_pool_state(day: str, log_dir: Optional[str] = None, ramdisk_dir: Optional[str] = None) -> Optional[HotPoolState]:
    """Restore an independent complete state on every call, including cache hits."""
    return _load_hot_pool_state(day, log_dir, ramdisk_dir, ui_only=False)


def load_hot_pool_ui_state(day: str, log_dir: Optional[str] = None, ramdisk_dir: Optional[str] = None) -> Optional[HotPoolState]:
    """Read-only display projection; production recovery never consumes this cache."""
    return _load_hot_pool_state(day, log_dir, ramdisk_dir, ui_only=True)


def _load_hot_pool_state(day, log_dir, ramdisk_dir, ui_only, _retry=0):
    write_dir, local_dir = _resolve_hot_pool_dirs(log_dir, ramdisk_dir)
    if local_dir is None:
        return None
    candidates = []
    for d in (write_dir, local_dir):
        if not d:
            continue
        cand = os.path.join(d, f"hot_pool_{day}.json")
        if os.path.exists(cand) and all(os.path.normcase(cand) != os.path.normcase(x[1]) for x in candidates):
            try:
                order = _extract_snapshot_order_fast(cand)
            except Exception:
                order = (0.0, 0)
            candidates.append((order, cand, d))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, p, target_dir = candidates[0]
    try:
        st = os.stat(p)
        signature = (st.st_mtime_ns, st.st_size, st.st_ino)
        is_test = _is_running_pytest()
        cache_key = (day, target_dir, is_test, ui_only)
        with _IO_CACHE_LOCK:
            cached = _LOADED_HOT_POOL_CACHE.get(cache_key)
            if cached is not None and cached[0] != signature:
                cached = None
        if cached is not None and ui_only:
            return cached[2].create_ui_snapshot()
        if cached is not None:
            import pickle
            data = pickle.loads(cached[1])
        else:
            with open(p, "rb") as f:
                raw = f.read()
                st = os.fstat(f.fileno())
                signature = (st.st_mtime_ns, st.st_size, st.st_ino)
            from ats.snapshot_codec import read_snapshot, ui_projection
            raw, data = read_snapshot(raw, target_dir, ui_only, return_data=True)
            if ui_only:
                del raw
                if (data.get("frame_diagnostics") or {}).get("history_projection") != "display_summary":
                    data = ui_projection(data)  # Legacy snapshots combine display and recovery state.
        if data.get("current_trade_date") != day:
            raise ValueError("snapshot trade_date mismatch")
        if not _is_running_pytest() and data.get("environment") == "test":
            raise ValueError("test snapshot in production directory")
        for collection in ("candidates", "seats"):
            for code, item in (data.get(collection) or {}).items():
                if not (str(code).isdigit() and len(str(code)) == 6 and item.get("trade_date") == day):
                    raise ValueError("invalid snapshot code/trade_date")
        if ui_only:
            projection = HotPoolState.from_ui_dict(data)
            projection._ui_file_signature = (p, signature)
            with _IO_CACHE_LOCK:
                if len(_LOADED_HOT_POOL_CACHE) >= 2 and cache_key not in _LOADED_HOT_POOL_CACHE:
                    oldest = next(iter(_LOADED_HOT_POOL_CACHE))
                    _LOADED_HOT_POOL_CACHE.pop(oldest, None)
                # Display hits only use the projection; retaining decompressed JSON duplicates it.
                _LOADED_HOT_POOL_CACHE[cache_key] = (signature, None, projection)
            return projection.create_ui_snapshot()

        loaded = HotPoolState.from_dict(data)
        projection = cached[2] if cached else None
        import pickle
        cached_blob = cached[1] if cached is not None else pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL)
        with _IO_CACHE_LOCK:
            if len(_LOADED_HOT_POOL_CACHE) >= 2 and cache_key not in _LOADED_HOT_POOL_CACHE:
                oldest = next(iter(_LOADED_HOT_POOL_CACHE))
                _LOADED_HOT_POOL_CACHE.pop(oldest, None)
            _LOADED_HOT_POOL_CACHE[cache_key] = (signature, cached_blob, projection)
        return loaded
    except Exception as exc:
        from ats.snapshot_codec import SnapshotBusy
        if isinstance(exc, SnapshotBusy) and _retry == 0:
            return _load_hot_pool_state(day, log_dir, ramdisk_dir, ui_only, _retry=1)
        logger.warning("[HotPool] 读取状态异常 %s: %s", p, exc)
        return None


def load_previous_day_carry_states(current_day: str, log_dir: Optional[str] = None, ramdisk_dir: Optional[str] = None) -> Dict[str, StockSeatState]:
    write_dir, local_dir = _resolve_hot_pool_dirs(log_dir, ramdisk_dir)
    if local_dir is None:
        return {}
    day_set = set()
    for scan_dir in {d for d in (write_dir, local_dir) if d}:
        for p in glob.glob(os.path.join(scan_dir, "hot_pool_????-??-??.json")):
            day_str = os.path.basename(p)[9:-5]
            if day_str < current_day:
                day_set.add(day_str)
    days = sorted(day_set, reverse=True)
    for day in days:
        previous = load_hot_pool_state(day, log_dir, ramdisk_dir)
        if previous is not None:
            return {code: st for code, st in previous.seats.items()
                    if st.seat in ("BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER")
                    or st.evidence.get("tracking_reserve")}
    return {}
