# -*- coding: utf-8 -*-
"""ats/fusion/replay.py — 按日回放引擎（盘后即可跑，不必等 10 个交易日）。

为什么需要它：
    影子模式要等真实交易日累积样本，一轮迭代至少一天，开发节奏被市场日历绑死。
    本模块把"已经发生的行情"重新喂进融合引擎，当天收盘后就能看到：
        1) 各档位在这套行情里的分布；
        2) 每个决策之后 MFE / MAE / 收盘收益；
        3) 温度与翻转状态在盘中怎么走；
        4) 与现有信号账本（RADAR/WATCH/TRADE）的分歧点。
    改一次权重或阈值，重跑一次回放，当天就能判断方向对不对。

数据来源（全部离线，不联网、不下单）：
    - 3 分钟线：RAMDisk `minute_kline_cache.pkl`（`MinuteKlineCache.save_cache` 的 v2 格式），
      实测覆盖 5576 只 × 最近 5 个交易日 × 每日约 77 根。
    - 信号账本：`logs/signal_snapshots/signal_ledger_latest.json.gz`（当日 entries）。
    - 温度历史：`logs/market_temp_history.json`（可选，缺失时用横截面自算）。

必须说清的近似（不要当成精确回测）：
    - 没有盘口逐笔：`taker_buy_ratio` / `bid_pressure` 取中性 50，`structure_clarity` 取 0；
    - 没有真实 VWAP：用 3 分钟线的 (H+L+C)/3 按量加权近似；
    - 没有真实底台：用 `max(当日最低, 均价×0.985)` 作为止损锚代理，并在 evidence 标注；
    - 没有板块共振：取中性 50。
    因此本引擎用于"方向验证与阈值标定"，不用于估算收益曲线。
"""

from __future__ import annotations

import json
import copy
import logging
import os
import pickle
import threading
import time
import weakref
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from ats.fusion.adapter import today_str
from ats.fusion.engine import FusionEngine, leadership_value
from ats.fusion.kernel import compute_tier_floor, resolve_prime_leader
from ats.fusion.launch_signal import classify_launch
from ats.fusion.regime import (
    MarketRegime,
    MarketRegimeTracker,
    RegimeSample,
)
from ats.fusion.contract import SignalEvent

logger = logging.getLogger(__name__)
from ats.fusion.names import name_of
from ats.fusion.trade_sim import T1Simulator, render_trades, summarize_trades
from ats.fusion.context import get_daily_context
from ats.fusion.anomaly import counter_reclaim, detect_patterns, pattern_score, rolling_vwaps, PATTERN_COUNTER_HOLD, PATTERN_COUNTER_RECLAIM, PATTERN_LATENT_BREAK
from ats.fusion.observation import build_observation_evidence, observation_reason
from ats.fusion.premarket import get_premarket
from ats.fusion.structure import classify as classify_structure
from ats.fusion.tracker import RaceTracker, TrackConfig, render_entries, STAGE_ENTER, STAGE_EVICT
from ats.fusion.trap import detect_traps, cross_day_risk, render_traps
from ats.fusion.panel import build_panel, render_panel
from ats.fusion.market_ctx import MarketHistory, DEFAULT_PATH as MARKET_PATH
from ats.fusion.vanguard import SectorClock, LABEL_FOLLOW, LABEL_VANGUARD, LABEL_FLAG, LABEL_PRIME, LABEL_STRIKE
from ats.fusion.structure_timeline import StructureTimeline, STATUS_BROKEN, STATUS_EVICTED, STATUS_LABEL
from ats.fusion.lifecycle import CapitalGauge, MarketLifecycle, VanguardWatch
from ats.fusion.sector import get_sector_map, get_theme_map, sector_strength, load_external_heat
from dataclasses import replace

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_LIMIT_MAIN = 9.8
_LIMIT_GROWTH = 19.6
# 滚动悬空垫的窗口长度（分钟）。与实盘 enrich.intraday_fields(cushion_window=20) 的 20 根 1 分钟线等价。
# 回放缓存可能有错位 bar，按合并时钟的真实时间截取窗口。
STRUCT_CUSHION_MINUTES = 20
MINUTE_PUBLICATION_LAG = 60


# ---------------------------------------------------------------------------
# 热循环标量助手：np.clip / np.mean / np.isfinite 在 5 位数量级的调用下，
# numpy 分发开销占掉 30% 以上回放耗时（实测单日 92s → 优化后见 _perf_probe）。
# 语义与 numpy 完全一致（NaN 原样透传），只省分发开销。
# ---------------------------------------------------------------------------
def _clamp(v: float, lo: float, hi: float) -> float:
    if v != v:                      # NaN 原样返回，与 np.clip 一致
        return v
    return lo if v < lo else (hi if v > hi else v)


def _mean_small(a) -> float:
    """短序列（<32 个元素）均值：比 np.mean 快 3~5 倍，空序列返回 NaN（与 np.mean 一致）。"""
    lst = a.tolist() if hasattr(a, "tolist") else a
    if not lst:
        return float("nan")
    s = 0.0
    for x in lst:
        s += x
    return s / len(lst)


def _clean(a) -> List[float]:
    """去掉 NaN（等价 a[~np.isnan(a)]，但短序列更快）。"""
    lst = a.tolist() if hasattr(a, "tolist") else list(a)
    return [x for x in lst if x == x]


from math import isfinite as _isfinite, isnan as _isnan  # noqa: E402


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------
def _app_root() -> str:
    from sys_utils import get_app_root
    return get_app_root()


def default_cache_path() -> str:
    """分钟线缓存路径：走 cct 解析 ramdisk（不写死盘符），找不到返回空串。

    注意用 `get_ramdisk_path`（保留原扩展名），不能用 `get_run_path_tdx_Path`
    ——后者固定拼 `.h5`，对 `.pkl` 会解析出错误路径。
    """
    try:
        from JohnsonUtil import commonTips as cct  # type: ignore

        p = cct.get_ramdisk_path("minute_kline_cache.pkl")
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    for cand in (
        os.path.join(_app_root(), "logs", "minute_kline_cache.pkl"),
        os.path.join(_app_root(), "minute_kline_cache.pkl"),
    ):
        if os.path.exists(cand):
            return cand
    return ""


_MINUTE_CACHE_LOCK = threading.RLock()
_MINUTE_CACHE_PIN_LOCK = threading.Lock()
_MINUTE_CACHE_PINS = weakref.WeakSet()
_MINUTE_CACHE_ENTRY = None


class _MinuteCache(dict):
    def __init__(self, values, owner=None):
        super().__init__(values)
        self._owner = owner


class _MinuteCachePin:
    snapshot = None


def retain_minute_cache():
    """Keep the latest cache while a replay dialog is open."""
    pin = _MinuteCachePin()
    with _MINUTE_CACHE_PIN_LOCK:
        _MINUTE_CACHE_PINS.add(pin)
    return pin


def _pin_minute_cache(snapshot):
    with _MINUTE_CACHE_PIN_LOCK:
        for pin in list(_MINUTE_CACHE_PINS):
            pin.snapshot = snapshot


def load_minute_cache(path: Optional[str] = None) -> Dict[str, np.ndarray]:
    """读取 MinuteKlineCache v2 文件，返回 {code: structured array}。坏文件返回空。

    内置基于 (path, mtime_ns, size) 的进程级只读共享缓存，避免多个模块/Worker
    各自反序列化整份分钟线缓存造成数 GB 内存重复驻留。
    """
    global _MINUTE_CACHE_ENTRY
    path = path or default_cache_path()
    if not path:
        return {}
    abs_path = os.path.abspath(path)
    with _MINUTE_CACHE_LOCK:
        try:
            st = os.stat(abs_path)
            signature = (abs_path, st.st_mtime_ns, st.st_size, st.st_ino)
            entry = _MINUTE_CACHE_ENTRY
            if entry is not None and entry[0] == signature:
                snapshot = entry[1]()
                if snapshot is not None:
                    _pin_minute_cache(snapshot)
                    return _MinuteCache(snapshot, owner=snapshot)
            # Active readers retain their version. Release the dialog's copy of
            # the superseded cache before decoding a new version.
            _MINUTE_CACHE_ENTRY = None
            _pin_minute_cache(None)
            # Keep cold readers behind the same lock until a complete version
            # is available. Stat the opened file if an atomic replace raced us.
            with open(abs_path, "rb") as f:
                st = os.fstat(f.fileno())
                magic = f.read(4)
                f.seek(0)
                if magic == _ZSTD_MAGIC:
                    import zstandard as zstd

                    with zstd.ZstdDecompressor().stream_reader(f) as reader:
                        obj = pickle.load(reader)
                else:
                    obj = pickle.load(f)
        except Exception:
            entry = _MINUTE_CACHE_ENTRY
            if entry is not None and entry[0][0] == abs_path:
                _MINUTE_CACHE_ENTRY = None
                _pin_minute_cache(None)
            return {}
        data = obj.get("data") if isinstance(obj, dict) else None
        if not isinstance(data, dict):
            return {}
        snapshot = _MinuteCache({str(k).zfill(6): v for k, v in data.items() if isinstance(v, np.ndarray) and len(v)})
        signature = (abs_path, st.st_mtime_ns, st.st_size, st.st_ino)
        _MINUTE_CACHE_ENTRY = (signature, weakref.ref(snapshot))
        _pin_minute_cache(snapshot)
        return _MinuteCache(snapshot, owner=snapshot)


@lru_cache(maxsize=64)
def day_bounds(day: str) -> Tuple[int, int]:
    st = time.strptime(day, "%Y-%m-%d")
    start = int(time.mktime((st.tm_year, st.tm_mon, st.tm_mday, 0, 0, 0, 0, 0, -1)))
    return start, start + 86400


def native_bar_volume_ratio(volumes, window=20):
    """量比只用此前真实bar；市场并集时间轴的前值补齐不能变成额外成交。"""
    values = np.asarray(volumes, dtype="float64")
    values = np.where(np.isfinite(values) & (values > 0), values, 0.0)
    prefix = np.r_[0.0, np.cumsum(values)]
    positions = np.arange(len(values))
    counts = np.minimum(positions, window)
    previous = prefix[positions] - prefix[np.maximum(0, positions - window)]
    means = np.divide(previous, counts, out=np.zeros_like(values), where=counts > 0)
    ratios = np.divide(values, means, out=np.ones_like(values), where=means > 0)
    return np.where(values > 0, ratios, 0.0)


def _is_growth_board(code: str) -> bool:
    return code.startswith(("300", "301", "688", "689"))


# ---------------------------------------------------------------------------
# 配置与结果
# ---------------------------------------------------------------------------
@dataclass
class ReplayConfig:
    top_n: int = 600                 # 参与回放的标的数（按成交额代理排序）
    structure_seed_n: int = 100      # TK 历史结构池补充名额
    step: int = 1                    # 每 N 根 bar 评估一次
    min_bars: int = 1                # 当前时点之前所需的最少 bar 数
    record_tier_min: int = 1         # 只记录 L1 以上（否决原因单独计数）
    max_records: int = 20000
    focus_codes: Tuple[str, ...] = ()   # 验收标的：无论成交额排名如何都纳入
    cuts_mode: str = "percentile"    # percentile=按当日分位自适应；fixed=用配置固定阈值
    hold_days: int = 2               # T+1 模拟最长持有交易日
    target_pct: float = 6.0          # 止盈目标
    max_positions_per_day: int = 5   # 每日最多开仓数（按级别+RAR 取前 N）
    fill_mode: str = "limit"         # limit=挂区间限价等回踩；market=次根开盘市价
    require_pattern: bool = True     # L3+ 必须命中至少一种异动形态（千金买马骨）
    pattern_floor: bool = False      # 形态是否可以直接抬级别（挖掘显示会稀释质量，默认关）
    struct_floor: bool = True        # 结构验证/箱体悬空是否直通 L4（A/B 验证用，默认开）
    first_only: bool = False         # 每只票首次 L2+ 后不再评估（全市场自选用，省 3~5 倍）
    track: bool = True               # 赛马跟踪：带旧信号、第一波入局、入局后剔除
    track_enter_persist: float = 55.0   # 入局所需持续性分
    track_max_chase: float = 5.0        # 首异动到入局的最大涨幅（第一波）
    state_path: str = ""             # 跟踪器状态落盘路径（空=不落盘）；用于跨日携带
    market_path: str = ""            # 市场上下文（温度/冰点天数）落盘路径
    persist_context: bool = False    # 仅显式启用时写入跨日上下文
    use_production_history: bool = True
    history_root: str = ""
    enable_hot_pool: bool = False    # 热榜持续跟踪开关
    hot_pool_continuity: bool = True  # 接续截至开盘前可见的历史分钟结构与观察轨迹
    hot_pool_same_clock_volume: bool = False  # 仅供实验；默认保留原生短窗量比准入
    hot_pool_config: Optional[Any] = None  # 热榜试验参数集 (HotPoolProvisionalConfig)
    selection_evidence_root: str = ""  # 可选、带采集时间的归档；禁止回填未来快照。


@dataclass
class ReplayResult:
    day: str
    records: List[Dict[str, Any]] = field(default_factory=list)
    regime_series: List[Dict[str, Any]] = field(default_factory=list)
    tier_stats: Dict[str, Any] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)
    orders: List[Any] = field(default_factory=list)
    trades: List[Any] = field(default_factory=list)
    trade_stats: Dict[str, Any] = field(default_factory=dict)
    entries: List[Dict[str, Any]] = field(default_factory=list)   # 赛马入局/剔除事件
    launch_signals: List[Dict[str, Any]] = field(default_factory=list)
    hot_pool_events: List[Dict[str, Any]] = field(default_factory=list)
    hot_pool_seats: Dict[str, Any] = field(default_factory=dict)
    hot_pool_candidates: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "meta": self.meta,
            "tier_stats": self.tier_stats,
            "regime_series": self.regime_series,
            "orders": [o.to_dict() for o in self.orders],
            "trades": [t.to_dict() for t in self.trades],
            "trade_stats": self.trade_stats,
            "entries": self.entries,
            "launch_signals": self.launch_signals,
            "hot_pool_events": self.hot_pool_events,
            "hot_pool_seats": self.hot_pool_seats,
            "hot_pool_candidates": self.hot_pool_candidates,
            "records": self.records,
        }


def percentile_cuts(samples: List[float], floors: Optional[Dict[int, float]] = None) -> Tuple[Tuple[float, int], ...]:
    """按 RAR 分位生成自适应分档，并受绝对下限约束（单序列版本）。"""
    floors = floors or {4: 68.0, 3: 60.0, 2: 52.0, 1: 45.0}
    if not samples:
        return tuple((floors[t], t) for t in (4, 3, 2, 1))
    arr = np.asarray(samples, dtype="float64")
    cuts = []
    for tier, q in ((4, 98.0), (3, 92.0), (2, 80.0), (1, 60.0)):
        cut = float(np.percentile(arr, q))
        cuts.append((round(max(floors[tier], cut), 1), tier))
    return tuple(cuts)


def cross_section_cuts(
    rar_by_t: Dict[int, List[float]],
    floors: Optional[Dict[int, float]] = None,
) -> Tuple[Tuple[float, int], ...]:
    """按时点横截面分位取中位数作为分档阈值。

    为什么不用全样本分位：
        全样本会被"强势股被评估更多次"污染（越强的票越常进入评估），
        导致阈值随参与标的数漂移。按时点横截面算，等于问"此刻它排第几"，
        与标的池大小无关，也与"某只票今天很活跃"无关。
    """
    floors = floors or {4: 68.0, 3: 60.0, 2: 52.0, 1: 45.0}
    per_q: Dict[float, List[float]] = {98.0: [], 92.0: [], 80.0: [], 60.0: []}
    for _t, vals in rar_by_t.items():
        if len(vals) < 20:
            continue
        arr = np.asarray(vals, dtype="float64")
        for q in per_q:
            per_q[q].append(float(np.percentile(arr, q)))
    cuts = []
    for tier, q in ((4, 98.0), (3, 92.0), (2, 80.0), (1, 60.0)):
        vals = per_q[q]
        cut = float(np.median(vals)) if vals else floors[tier]
        cuts.append((round(max(floors[tier], cut), 1), tier))
    return tuple(cuts)


# ---------------------------------------------------------------------------
# 回放主体
# ---------------------------------------------------------------------------
def hot_pool_validation(events, seats, baseline_records, codes, clock, prices, false_kill_mfe_pct=3.0, valid_bars=None):
    """只比较独立原梯度 L2+；误杀定义为淘汰后至收盘 MFE 达到阈值。"""
    baseline = {}
    for row in baseline_records:
        if row.get("tier", 0) >= 2 and not row.get("veto_reason"):
            code = row["code"]
            baseline[code] = min(baseline.get(code, float("inf")), row["ts"])
    leads = []
    unmatched = []
    for code, seat in seats.items():
        observed = seat.get("first_observed_ts_today", 0.0)
        if observed <= 0:
            continue
        if code in baseline:
            leads.append(dict(code=code, observed_ts=observed, baseline_ts=baseline[code],
                              lead_seconds=baseline[code] - observed))
        else:
            unmatched.append(code)
    row_of = {code: i for i, code in enumerate(codes)}
    evictions = []
    transitions = {}
    for event in events:
        key = event.get("to_seat", event.get("type", "unknown"))
        transitions[key] = transitions.get(key, 0) + 1
        if event.get("type") != "SEAT_EVICTION":
            continue
        idx = row_of.get(event["code"])
        px = float(event.get("price") or 0)
        future = np.asarray(clock) > event["ts"]
        if idx is not None and valid_bars is not None:
            future &= valid_bars[idx]
        if idx is None or px <= 0 or not future.any():
            evictions.append(dict(code=event["code"], ts=event["ts"], mfe_pct=None, mae_pct=None))
            continue
        high = np.asarray(prices["high"][idx])[future]
        low = np.asarray(prices["low"][idx])[future]
        high = high[np.isfinite(high) & (high > 0)]
        low = low[np.isfinite(low) & (low > 0)]
        mfe = (float(high.max()) / px - 1) * 100 if len(high) else None
        mae = (float(low.min()) / px - 1) * 100 if len(low) else None
        evictions.append(dict(code=event["code"], ts=event["ts"], mfe_pct=mfe, mae_pct=mae))
    measured = [e for e in evictions if e["mfe_pct"] is not None and e["mae_pct"] is not None]
    return dict(baseline="independent_gradient_L2+", lead_samples=leads,
                matched_count=len(leads), unmatched_codes=unmatched,
                lead_seconds_median=float(np.median([s["lead_seconds"] for s in leads])) if leads else None,
                transition_counts=transitions, evictions=evictions,
                eviction_measured_count=len(measured), eviction_unmeasured_count=len(evictions) - len(measured),
                false_kill_mfe_threshold_pct=false_kill_mfe_pct,
                false_kill_rate=sum(e["mfe_pct"] >= false_kill_mfe_pct for e in measured) / len(measured) if measured else None,
                evaluation_horizon="strictly_after_eviction_until_close")


class DayReplay:
    """把一个交易日的 3 分钟线重放成融合决策流。"""

    def __init__(
        self,
        cache: Optional[Dict[str, np.ndarray]] = None,
        engine: Optional[FusionEngine] = None,
        config: Optional[ReplayConfig] = None,
        cache_path: Optional[str] = None,
    ):
        self.cache = cache if cache is not None else load_minute_cache(cache_path)
        self.cfg = config or ReplayConfig()
        from ats.fusion.selection_evidence import SelectionEvidence
        self.selection_evidence = SelectionEvidence()
        self.engine = engine or FusionEngine(params={"struct_floor": bool(self.cfg.struct_floor)})
        self._base_cuts = self.engine.cuts
        self._day_cache: Dict[Tuple[str, str], Dict[str, np.ndarray]] = {}
        # 赛马跟踪器：跨日复用同一实例才能携带"昨日入局"状态
        self.tracker: Optional[RaceTracker] = None
        self._last_day: str = ""   # 上一次 run() 的日期：同一天重跑要先清状态，否则入局数为 0

    # -- 基础取数 ---------------------------------------------------------
    def days(self) -> List[str]:
        """完整扫描缓存日期；至少一只标的有两根有效价格 bar 才可回放。"""
        seen: set = set()
        for arr in self.cache.values():
            if arr is None or not len(arr):
                continue
            valid = np.isfinite(arr["time"]) & (arr["time"] > 0)
            for field in ("open", "high", "low", "close"):
                valid &= np.isfinite(arr[field]) & (arr[field] > 0)
            valid &= np.isfinite(arr["volume"]) & (arr["volume"] >= 0)
            # A 股时间按 UTC+8 归日，重复时间戳不能冒充两根 bar。
            times = np.unique(arr["time"][valid].astype("int64"))
            days, counts = np.unique((times + 8 * 3600) // 86400, return_counts=True)
            for day in days[counts >= 2]:
                seen.add(time.strftime("%Y-%m-%d", time.gmtime(int(day) * 86400)))
        return sorted(seen)

    def _slice_day(self, code: str, day: str) -> Optional[Dict[str, np.ndarray]]:
        key = (code, day)
        if key in self._day_cache:
            return self._day_cache[key]
        series = self._read_day(code, day)
        if series is not None:
            self._day_cache[key] = series
        return series

    def _raw_day(self, code, day):
        """Return confirmed bars and the time at which each became visible."""
        arr = self.cache.get(code)
        if arr is None or len(arr) == 0:
            return None
        start, end = day_bounds(day)
        ts = arr["time"].astype("int64", copy=False)
        mask = (ts >= start) & (ts < end)
        if not mask.any():
            return None
        sub = arr[mask]
        # 生产缓存按分钟截断时间，上一根的最终成交量在下一条行情到达时补写。
        # 等下一条所属分钟结束后才使用完整 OHLCV；最后一根没有后续确认，不参与回放。
        if len(sub) < 2:
            return None
        available_ts = sub["time"][1:].astype("int64", copy=False) + MINUTE_PUBLICATION_LAG
        return sub[:-1], available_ts

    def _read_day_volume(self, code, day):
        raw = self._raw_day(code, day)
        if raw is None:
            return None
        sub, available_ts = raw
        volume = sub["volume"].astype("float64")
        return {"ts": available_ts, "volume": volume, "cum_vol": np.cumsum(volume)}

    def _read_day(self, code: str, day: str) -> Optional[Dict[str, np.ndarray]]:
        """Build one slice without retaining its derived arrays during a one-pass market scan."""
        raw = self._raw_day(code, day)
        if raw is None:
            return None
        sub, available_ts = raw
        v = sub["volume"].astype("float64")
        close = sub["close"].astype("float64")
        high = sub["high"].astype("float64")
        low = sub["low"].astype("float64")
        tp = (high + low + close) / 3.0
        cum_v = np.cumsum(v)
        # 原始缓存未保存成交额时保持未知，不能以典型价乘成交量冒充实际成交额。
        names = sub.dtype.names or ()
        field = "amount_yuan" if "amount_yuan" in names else "amount" if "amount" in names else None
        amounts = sub[field].astype("float64") if field else np.full(len(sub), np.nan)
        valid_amount = np.isfinite(amounts) & (amounts >= 0)
        if field == "amount":
            unit_price = np.divide(amounts, np.maximum(v, 1e-9))
            valid_amount &= ((v == 0) & (amounts == 0)) | ((v > 0) & (unit_price >= low * .95) & (unit_price <= high * 1.05))
        amounts = np.where(valid_amount, amounts, np.nan)
        cumulative_amount = np.cumsum(amounts)
        vwap = np.divide(np.cumsum(tp * v), np.maximum(cum_v, 1e-9))
        # --- 盘口代理：3 分钟线能推出来的两个量 ---
        # 外盘占比：用**滚动 10 根**而不是全天累计。
        # 累计口径是滞后的：早盘走弱会把全天的外盘占比压住，
        # 等下午真加速时它还在低位，导致"启动"被误判为"承接差"。
        bar_up = close > sub["open"].astype("float64")
        buy_v = np.where(bar_up, v, 0.0)
        win = np.ones(10)
        roll_buy = np.convolve(buy_v, win, "full")[: len(buy_v)]
        roll_vol = np.convolve(v, win, "full")[: len(v)]
        taker = np.divide(roll_buy, np.maximum(roll_vol, 1e-9)) * 100.0
        # 买盘压：收盘在 bar 区间中的位置，映射到 40~80
        rng = np.maximum(high - low, 1e-6)
        bid = 40.0 + (close - low) / rng * 40.0
        above_vwap = (close >= vwap).astype("float64")
        out = {
            "ts": available_ts,
            "bar_time": sub["time"].astype("int64"),
            "open": sub["open"].astype("float64"),
            "high": high,
            "low": low,
            "close": close,
            "volume": v,
            "cum_vol": cum_v,
            "bar_amount": amounts,
            "cum_amount": cumulative_amount,
            "vwap": vwap,
            "taker": taker,
            "bid": bid,
            "above_vwap": above_vwap,
            "minutes_above_vwap": np.cumsum(above_vwap) * 3.0,
        }
        return out

    def _prev_close(self, code: str, day: str) -> float:
        arr = self.cache.get(code)
        if arr is None or len(arr) == 0:
            return 0.0
        start, _ = day_bounds(day)
        ts = arr["time"].astype("int64", copy=False)
        mask = ts < start
        if mask.any():
            return float(arr["close"][mask][-1])
        # 缓存首日用截至昨日的 TK 日线，不把当日开盘价冒充前收。
        ctx = get_daily_context()
        return float(ctx.asof(code, day).get("close_pre1") or 0.0) if ctx.ok else 0.0

    def _prev_high(self, code: str, day: str) -> float:
        arr = self.cache.get(code)
        if arr is None or len(arr) == 0:
            return 0.0
        start, _ = day_bounds(day)
        ts = arr["time"].astype("int64", copy=False)
        mask = ts < start
        if not mask.any():
            return 0.0
        sub = arr[mask]
        last_day = time.strftime("%Y-%m-%d", time.localtime(int(sub["time"][-1])))
        d_start, d_end = day_bounds(last_day)
        times = sub["time"].astype("int64", copy=False)
        m2 = (times >= d_start) & (times < d_end)
        if not m2.any():
            return 0.0
        return float(np.max(sub["high"][m2]))

    # -- 宇宙与矩阵 -------------------------------------------------------
    def _universe(self, day: str, focus: Iterable[str] = (), active_only: bool = False, include_focus: bool = True) -> List[str]:
        scored: List[Tuple[float, str]] = []
        for code in self.cache:
            prev = self._prev_close(code, day)
            if prev <= 0:
                continue
            # 用最近一个历史交易日的成交量选池，不能使用当日收盘数据。
            arr = self.cache[code]
            start, _ = day_bounds(day)
            prior = arr[arr["time"] < start]
            if len(prior):
                prior_day = time.strftime("%Y-%m-%d", time.localtime(int(prior["time"][-1])))
                prior_start, _ = day_bounds(prior_day)
                prior = prior[prior["time"] >= prior_start]
                amount_proxy = float(np.sum(prior["volume"]) * prior["close"][-1])
            else:
                amount_proxy = 0.0
            scored.append((amount_proxy, code))
        scored.sort(reverse=True)
        picked = [c for _, c in scored[: max(1, self.cfg.top_n)]]
        if self.cfg.structure_seed_n > 0:
            ctx = get_daily_context()
            if ctx.ok:
                seeds = ctx.box10_pool(day) | ctx.structure_pool(day)
                picked_set = set(picked)
                extra = [c for _, c in scored if c in seeds and c not in picked_set]
                picked.extend(extra[:self.cfg.structure_seed_n])

        # 验收标的强制纳入：哪怕成交额排不进 TopN
        for raw in (list(focus) + list(self.cfg.focus_codes)) if include_focus else ():
            code = str(raw).strip().zfill(6)
            if code in self.cache and code not in picked and self._slice_day(code, day) is not None:
                picked.append(code)
        return picked

    def _align(self, codes: List[str], day: str, *, include_hot_pool=True) -> Optional[Dict[str, Any]]:
        """把不同标的的 bar 对齐到统一时钟（取并集时间戳，缺失用前值填充）。"""
        available, timestamps = [], set()
        for code in dict.fromkeys(codes):
            cached = self._day_cache.get((code, day))
            raw = None if cached is not None else self._raw_day(code, day)
            if cached is not None or raw is not None:
                available.append(code)
                timestamps.update(map(int, cached["ts"] if cached is not None else raw[1]))
        if not available:
            return None

        clock = sorted(timestamps)
        codes = available
        n_code, n_t = len(codes), len(clock)
        fields = ("close", "high", "low", "vwap", "volume", "cum_vol", "taker", "bid", "minutes_above_vwap")
        if include_hot_pool:
            fields += ("open", "bar_amount", "cum_amount", "above_vwap")

        mat = {key: np.full((n_code, n_t), np.nan, dtype="float64") for key in fields}
        prev_close = np.zeros(n_code, dtype="float64")
        prev_high = np.zeros(n_code, dtype="float64")
        day_open = {}
        ref = np.array(clock, dtype="int64")
        new_bar = np.zeros((n_code, n_t), dtype=bool)
        quote_ts = np.zeros((n_code, n_t), dtype="int64") if include_hot_pool else None
        hp_volume_ratio = np.zeros((n_code, n_t), dtype="float64") if include_hot_pool else None

        for i, code in enumerate(codes):
            # Retain native bars only when scoring actually requests them.
            s = self._day_cache.get((code, day))
            if s is None:
                s = self._read_day(code, day)
            day_open[code] = float(s["open"][0])
            idx = np.searchsorted(s["ts"], ref, side="right") - 1
            valid = idx >= 0
            if not valid.any():
                continue
            pos = idx[valid]
            new_bar[i, valid] = s["ts"][pos] == ref[valid]
            if include_hot_pool:
                quote_ts[i, valid] = s["ts"][pos]
                hp_volume_ratio[i, valid] = native_bar_volume_ratio(s["volume"])[pos]
            for key in mat:
                if key in s:
                    mat[key][i, valid] = s[key][pos]
            prev_close[i] = self._prev_close(code, day)
            prev_high[i] = self._prev_high(code, day)

        return {
            "codes": codes,
            "clock": ref,
            "mat": mat,
            "new_bar": new_bar,
            "quote_ts": quote_ts,
            "hp_volume_ratio": hp_volume_ratio,
            "prev_close": prev_close,
            "prev_high": prev_high,
            "day_open": day_open,
            "limit_pct": np.array([_LIMIT_GROWTH if _is_growth_board(c) else _LIMIT_MAIN for c in codes]),
        }

    # -- 主流程 -----------------------------------------------------------
    def run(
        self,
        day: str,
        progress: Optional[Any] = None,
        focus: Iterable[str] = (),
        cuts_override: Optional[Tuple[Tuple[float, int], ...]] = None,
        collect_only: bool = False,
        first_only: Optional[bool] = None,
        active_only: bool = False,
        carry_codes: Iterable[str] = (),
        enable_hot_pool: Optional[bool] = None,
        hot_pool_carry_states: Optional[List[Dict[str, Any]]] = None,
    ) -> ReplayResult:
        day = day or today_str()
        if first_only is not None:
            self.cfg.first_only = bool(first_only)
        self.engine.cuts = cuts_override or self._base_cuts
        initial_candidates = set(self._universe(day, active_only=active_only, include_focus=False))
        carried = {str(code).zfill(6) for code in carry_codes if str(code).zfill(6) in self.cache}
        initial_candidates.update(carried)
        candidates = set(initial_candidates)
        for raw in list(focus) + list(self.cfg.focus_codes):
            code = str(raw).strip().zfill(6)
            if code in self.cache and self._slice_day(code, day) is not None:
                candidates.add(code)
        candidate_activation: Dict[str, float] = {}
        _use_hot_pool = enable_hot_pool if enable_hot_pool is not None else self.cfg.enable_hot_pool
        # 市场温度与板块强度使用完整分钟缓存；候选预算只限制个股评分。
        aligned = self._align(list(self.cache), day, include_hot_pool=_use_hot_pool)
        if aligned is None:
            return ReplayResult(day=day, meta={"error": "当日无可用分钟线", "codes": 0})

        codes = aligned["codes"]
        candidate_mask = np.array([c in candidates for c in codes], dtype=bool)
        mat = aligned["mat"]
        new_bar = aligned["new_bar"]
        quote_ts = aligned["quote_ts"]
        hp_volume_ratio = aligned["hp_volume_ratio"]
        prev_close = aligned["prev_close"]
        prev_high = aligned["prev_high"]
        limit_pct = aligned["limit_pct"]
        clock = aligned["clock"]
        n_code, n_t = mat["close"].shape

        # 大盘情绪上下文：连续冰点/低温天数（"饿了几天"）来自历史，不含当日
        try:
            mkt_hist = MarketHistory(self.cfg.market_path or MARKET_PATH)
            # 用 36 天日线回填宽度历史，才能算出"连续冰点第几天"（不依赖当日重算）
            if len(mkt_hist.days) < 5:
                mkt_hist.seed_from_daily()
        except Exception:
            mkt_hist = None
        day_ctx = mkt_hist.context_for(day, temp_open=50.0, breadth=0.0) if mkt_hist is not None else None
        if day_ctx is not None:
            logger.info("[replay] %s 上下文：%s", day, day_ctx.label())

        tracker = MarketRegimeTracker()
        regime_series: List[Dict[str, Any]] = []
        life_series: List[Dict[str, Any]] = []
        phase_path: List[Dict[str, Any]] = []      # 阶段变化轨迹（当日上下文沉淀用）
        _last_phase = ""
        records: List[Dict[str, Any]] = []
        dropped_records = 0
        veto_counts: Dict[str, int] = {}
        eval_count = 0
        launch_watch_first: Dict[Tuple[str, str], Dict[str, Any]] = {}
        launch_confirmed_first: Dict[Tuple[str, str], Dict[str, Any]] = {}
        launch_alerts: List[Dict[str, Any]] = []
        launch_alert_seen = set()
        launch_horizon_bars = 20  # 60 分钟，3 分钟 bar
        launch_check_counts: Dict[str, int] = {}
        launch_shape_evaluations = 0
        launch_shape_confirmed_evaluations = 0

        focus_set = {
            str(c).strip().zfill(6) for c in list(focus) + list(self.cfg.focus_codes)
        }
        focus_diag: Dict[str, Dict[str, Any]] = {}
        focus_trace: Dict[str, List[Dict[str, Any]]] = {}
        rar_samples: List[float] = []
        # 赛马跟踪：一只票一条状态，跨 bar 连续迭代（带旧信号）
        entries: List[Dict[str, Any]] = []
        race: Optional[RaceTracker] = None
        if self.cfg.track:
            # 同一天重复回放（阈值扫描/参数搜索会这么用）：跟踪器必须回到"当日开盘前"状态，
            # 否则第二遍所有票都已是 剔除/持有，入局数恒为 0——那不是信号消失，是状态没重置。
            if self.tracker is not None and self._last_day == day:
                self.tracker = None
            if self.tracker is None:
                self.tracker = RaceTracker(
                    TrackConfig(enter_persist=self.cfg.track_enter_persist,
                                enter_max_chase=self.cfg.track_max_chase)
                )
                if self.cfg.state_path:
                    try:
                        n_loaded = self.tracker.load(self.cfg.state_path)
                        if n_loaded:
                            logger.info("[replay] 已恢复跟踪状态 %d 只：%s", n_loaded, self.cfg.state_path)
                    except Exception as exc:
                        logger.warning("[replay] 恢复跟踪状态失败：%s", exc)
            race = self.tracker
        self._last_day = day
        _ev0 = len(race.events()) if race is not None else 0
        self._rar_by_t: Dict[int, List[float]] = {}

        fut_max, fut_min = _future_extremes(mat["close"])
        # 预计算滚动基准：把循环里的 4 次小切片变成一次矩阵运算
        vol_mean20 = _shift1(_roll_mean(mat["volume"], 20))
        rng_mean20 = _shift1(_roll_mean(mat["high"] - mat["low"], 20))
        prev_high20 = _shift1(_roll_max(mat["high"], 20))

        # 跨日结构：截至昨日（不含当日），避免未来函数
        try:
            _dctx = get_daily_context()
            daily_ctx = {c: _dctx.asof(c, day) for c in codes} if _dctx.ok else {}
        except Exception:
            daily_ctx = {}

        # 注意：tdx_last_df.h5 是"最新一天盘前"的快照，直接套到历史某天就是未来函数。
        # 历史回放一律用 DailyContext 按 (code, day) 现算的 VWAP10；盘前表只做兜底。
        vwap10_map = {}
        for _c in codes:
            _v = float((daily_ctx.get(_c) or {}).get("vwap10", 0.0))
            vwap10_map[_c] = _v
        latent: Dict[str, float] = {}
        reclaim_first: Dict[str, float] = {}
        # 赛道（板块）索引：个股分类是"蓄势"，板块才是"赛道"
        try:
            _sm = get_sector_map()
            sec_index = _sm.build_index(codes) if _sm.ok else {}
            _tm = get_theme_map()
            theme_index = _tm.build_index(codes) if _tm.ok else {}
            external_heat = load_external_heat(day)
        except Exception:
            _sm, sec_index, _tm, theme_index, external_heat = None, {}, None, {}, {}

        day_open_map = aligned["day_open"]

        done = np.zeros(n_code, dtype=bool)
        sector_clock = SectorClock()
        sector_clock.reset(day)
        prime_leader_by_sector: Dict[str, str] = {}  # sector -> code (板块总龙头唯一性)
        # 结构时间轴：与实盘 FusionShadow 同一套状态机（成立/失守/剔除/复活）
        struct_timeline = StructureTimeline()
        struct_timeline.reset(day)
        # 先锋队名册 + 资金冲锋号 + 阶段状态机（"先锋阵亡 -> 跟风鸟兽散 -> 退守"）
        vwatch = VanguardWatch()
        capital = CapitalGauge()
        life = MarketLifecycle()
        life_state = None
        _cap_ratio = 1.0            # 最近一根的资金量能比；无 bar 时保持中性 1.0
        _s_rate, _s_total = 1.0, 0  # 先锋存活率（最近 60 分钟窗口）；无 bar 时中性
        row_of = {c: i for i, c in enumerate(codes)}
        from ats.fusion.history_events import HistoricalEvents
        history = HistoricalEvents(self.cfg.history_root or _app_root(), day) if self.cfg.use_production_history else None

        hot_pool: Optional[Any] = None
        if _use_hot_pool:
            from ats.fusion.hot_pool import HotPoolState, HotPoolCalibratedConfig
            previous_pool = getattr(self, "last_hot_pool", None)
            carry_states = hot_pool_carry_states
            if carry_states is None and previous_pool is not None and previous_pool.current_trade_date < day:
                available_days = self.days()
                day_index = available_days.index(day) if day in available_days else -1
                if day_index > 0 and available_days[day_index - 1] == previous_pool.current_trade_date:
                    carry_states = previous_pool.seats
            hp_cfg = self.cfg.hot_pool_config or HotPoolCalibratedConfig()
            hot_pool = HotPoolState(config=hp_cfg)
            hot_pool.notifications_enabled = False
            hot_pool.seed_from_daily_context(
                trade_date=day,
                all_codes=codes,
                daily_ctx_getter=lambda c, d: daily_ctx.get(c) or {},
                seed_ts=float(clock[0]) if len(clock) else 0.0,
            )
            if carry_states:
                hot_pool.carry_from_previous_day(
                    trade_date=day,
                    carried_states=carry_states,
                    carry_ts=float(clock[0]) if len(clock) else 0.0,
                )
            if self.cfg.hot_pool_continuity and len(clock):
                from ats.fusion.hot_pool_history import build_history
                historical, diagnostics = build_history(self, get_daily_context(),
                    day_bounds(day)[0] - 1, limit=5 if previous_pool is None else 1,
                    root=(self.cfg.history_root or _app_root()) if self.cfg.use_production_history else None)
                if previous_pool is not None and previous_pool.current_trade_date < day:
                    hot_pool.merge_observation_history(previous_pool.observation_history,
                        day, float(clock[0]), previous_pool.history_diagnostics)
                hot_pool.merge_observation_history(historical, day, float(clock[0]), diagnostics)
        self.last_hot_pool = hot_pool

        launch_idx = np.full(n_code, -1, dtype="int64")
        day_high = np.full(n_code, np.nan)
        day_low = np.full(n_code, np.nan)

        prev_day_vol: Optional[np.ndarray] = None
        # _align 会前值填充缺失 bar，累计量必须直接取原始累计列，禁止再次累加补齐行。
        cum_volume_mat = mat["cum_vol"]
        historical_volume_ratio = None
        if hot_pool is not None and self.cfg.hot_pool_continuity:
            from ats.fusion.hot_pool_feed import volume_profiles, same_clock_ratios, verified_daily_mean
            profiles, reference_days = volume_profiles(self, day)
            historical_volume_ratio = np.full_like(cum_volume_mat, np.nan)
            for index, code in enumerate(codes):
                historical_volume_ratio[index] = same_clock_ratios(profiles, code, quote_ts[index], cum_volume_mat[index],
                    daily_mean=verified_daily_mean(daily_ctx.get(code) or {}))
            if self.cfg.hot_pool_same_clock_volume:
                hp_volume_ratio = historical_volume_ratio
            hot_pool.history_diagnostics["volume_reference_days"] = reference_days

        for t in range(n_t):
            close = mat["close"][:, t]
            high = mat["high"][:, t]
            low = mat["low"][:, t]
            vwap = mat["vwap"][:, t]
            vol = mat["volume"][:, t]
            valid = np.isfinite(close) & (close > 0) & np.isfinite(vwap) & (vwap > 0)

            # 当日高低点（滚动）
            day_high = np.where(valid, np.fmax(np.nan_to_num(day_high, nan=-1e9), high), day_high)
            day_low = np.where(valid, np.fmin(np.nan_to_num(day_low, nan=1e9), low), day_low)

            pct = np.where(prev_close > 0, (close / np.maximum(prev_close, 1e-9) - 1.0) * 100.0, 0.0)

            # 先手打点：首次涨幅>=1% 或 站上均价 0.5%
            bias = np.where(vwap > 0, (close / np.maximum(vwap, 1e-9) - 1.0) * 100.0, 0.0)
            newly = valid & (launch_idx < 0) & ((pct >= 1.0) | (bias >= 0.5))
            launch_idx = np.where(newly, t, launch_idx)

            # 市场横截面 -> 温度
            v = valid & (prev_close > 0)
            if v.sum() >= 20:
                up_ratio = float(np.mean(pct[v] > 0))
                lim_up = int(np.sum(pct[v] >= limit_pct[v] - 0.2))
                lim_down = int(np.sum(pct[v] <= -limit_pct[v] + 0.2))
                above_vwap = float(np.mean(close[v] >= vwap[v]))
                total_vol = float(np.nansum(vol[v]))
                amount_yoy = 1.0
                if prev_day_vol is not None and prev_day_vol > 0:
                    amount_yoy = min(1.5, max(0.5, total_vol / prev_day_vol))
                regime = tracker.update(
                    RegimeSample(
                        ts=int(clock[t]),
                        up_ratio=up_ratio,
                        limit_up=lim_up,
                        limit_down=lim_down,
                        seal_rate=0.8,
                        amount_yoy=amount_yoy,
                        index_vwap_ratio=above_vwap,
                    )
                )
            else:
                regime = tracker.regime

            if t % max(1, n_t // 12) == 0 or t == n_t - 1:
                regime_series.append(
                    {
                        "ts": int(clock[t]),
                        "time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                        "temp": round(regime.temp, 1),
                        "stage": regime.stage,
                        "flip": regime.flip_state,
                        "slope": round(regime.slope_5m, 2),
                        "up_ratio": round(float(np.mean(pct[v] > 0)), 3) if v.any() else 0.0,
                        "limit_up": int(np.sum(pct[v] >= limit_pct[v] - 0.2)) if v.any() else 0,
                    }
                )

            if history is not None:
                for hist_code, hist_kind, hist_data in history.advance(float(clock[t])):
                    eligible = ((hist_kind == "gradient" and hist_data.get("tier", 0) >= 1 and not hist_data.get("veto"))
                                or (hist_kind == "ledger" and hist_data.get("tier") in ("WATCH", "TRADE")))
                    if eligible and hist_code in row_of:
                        if hist_code not in initial_candidates:
                            candidate_activation.setdefault(hist_code, float(clock[t]))
                        candidate_mask[row_of[hist_code]] = True

            if hot_pool is not None:
                hp_quotes = {}
                if self.cfg.selection_evidence_root:
                    self.selection_evidence.refresh(self.cfg.selection_evidence_root, float(clock[t]))
                hp_obs_map = {}
                for idx_c, cd in enumerate(codes):
                    if valid[idx_c] and prev_close[idx_c] > 0 and 0 <= clock[t] - quote_ts[idx_c, t] <= 60:
                        _ratio_est = float(hp_volume_ratio[idx_c, t])
                        _open_px = float(day_open_map.get(cd) or close[idx_c])
                        # 传入截至当前 bar 的累计成交量（严格匹配动态 10V 口径）
                        cum_vol_val = float(cum_volume_mat[idx_c, t])
                        hp_quotes[cd] = {
                            "price": float(close[idx_c]),
                            "percent": float(pct[idx_c]),
                            "volume": cum_vol_val,
                            "vwap": float(vwap[idx_c]),
                            "trade": float(close[idx_c]),
                            "open": _open_px,
                            "high": float(day_high[idx_c]),
                            "low": float(day_low[idx_c]),
                            "ratio": _ratio_est,
                            "history_volume_ratio": (float(historical_volume_ratio[idx_c, t])
                                if historical_volume_ratio is not None and np.isfinite(historical_volume_ratio[idx_c, t]) else None),
                            "ts": float(quote_ts[idx_c, t]),
                            "source": "replay_minute_proxy",
                            "bar_open": float(mat["open"][idx_c, t]),
                            "bar_volume": float(mat["volume"][idx_c, t]),
                            "bar_amount": float(mat["bar_amount"][idx_c, t]),
                            "amount": float(mat["cum_amount"][idx_c, t]),
                            "selection_evidence": self.selection_evidence.view(cd, float(clock[t])),
                        }
                        hp_obs_map[cd] = {
                            "freshness": "same_day",
                            "trade_date": day,
                            "vwap": {
                                "timing": {"freshness": "same_day"},
                                "including_current": {},  # 动态10V由真实前9日与当日累计量合成
                            },
                        }
                # 实盘与回放严格对齐：全市场涨幅中位数 (median)
                fresh_pcts = [q["percent"] for q in hp_quotes.values()]
                cur_mkt_pct = float(np.median(fresh_pcts)) if len(fresh_pcts) >= hot_pool.config.min_valid_members else None
                hot_pool.market_evidence = dict(freshness="same_day" if cur_mkt_pct is not None else "unavailable",
                                                source="replay_bar", trade_date=day,
                                                sample_count=len(fresh_pcts), market_pct=cur_mkt_pct)
                hot_pool.step_frame(
                    trade_date=day,
                    event_ts=float(clock[t]),
                    quotes_map=hp_quotes,
                    daily_ctx_getter=lambda c, d: daily_ctx.get(c) or {},
                    obs_evidence_map=hp_obs_map,
                    market_pct=cur_mkt_pct,
                    source="replay_bar",
                )
                audit_hook = getattr(self, "_hot_pool_frame_hook", None)
                if audit_hook is not None:
                    audit_hook(hot_pool, float(clock[t]), hp_quotes)

            if t % max(1, self.cfg.step) != 0:
                continue

            if self.cfg.cuts_mode == "percentile" and not cuts_override and self._rar_by_t:
                self.engine.cuts = cross_section_cuts(self._rar_by_t)

            # 相对强度：个股 5 根 bar 收益 - 全池等权 5 根 bar 收益
            ret5_arr = ((close / np.maximum(mat["close"][:, t - 5], 1e-9) - 1.0) * 100.0
                        if t >= 5 else np.full(n_code, np.nan))
            mkt_ret5 = float(np.nanmean(ret5_arr)) if np.isfinite(ret5_arr).any() else 0.0
            mkt_pct = float(np.mean(pct[v])) if v.any() else 0.0
            mkt_median_pct = float(np.median(pct[v])) if v.any() else None

            # 赛道实时强度与排名（每个时点重算，避免用当日收盘）
            sec_strength: Dict[str, float] = {}
            sec_rank: Dict[str, float] = {}
            sec_breadth: Dict[str, float] = {}
            theme_strength: Dict[str, float] = {}
            theme_rank: Dict[str, float] = {}
            if theme_index:
                theme_strength = sector_strength(pct, valid, theme_index)
                if theme_strength:
                    _tv = np.array(sorted(theme_strength.values()))
                    for _k, _v in theme_strength.items():
                        theme_rank[_k] = float(np.searchsorted(_tv, _v) / max(1, len(_tv)))

            if sec_index:
                sec_strength = sector_strength(pct, valid, sec_index)
                if sec_strength:
                    _vals = np.array(sorted(sec_strength.values()))
                    for _k, _v in sec_strength.items():
                        sec_rank[_k] = float(np.searchsorted(_vals, _v) / max(1, len(_vals)))
                for _k, _idx in sec_index.items():
                    _m = valid[_idx]
                    if _m.sum() >= 3:
                        sec_breadth[_k] = float(np.mean(pct[_idx][_m] > 0))

            # 资金量能（冲锋号）：本根 bar 全市场成交额
            try:
                # 合并时钟上的前向填充只是价格快照，不能重复计入旧 bar 的成交额。
                _amt = float(np.nansum(np.where(new_bar[:, t], mat["volume"][:, t] * mat["close"][:, t], 0.0)))
            except Exception:
                _amt = 0.0
            _cap_ratio = capital.update(_amt)

            # 先锋队存活：已登记的排头兵/夺旗，跌破 10 日 VWAP 即阵亡
            for _vc in vwatch.alive_codes():
                _vi = row_of.get(_vc)
                if _vi is None:
                    continue
                _vp = float(mat["close"][_vi, t])
                if not np.isfinite(_vp):
                    continue
                vwatch.update(_vc, _vp, float(vwap10_map.get(_vc, 0.0) or 0.0), float(clock[t]))
            _s_alive, _s_total, _s_rate = vwatch.survival(now=float(clock[t]), window_s=3600.0)

            # 趋同度：全市场上涨占比 + 本赛道上涨占比 + 已动(>1%)占比
            # 用户："大家都已经异口同声趋同了，那时候出现的都是诱多"
            if valid.any():
                _breadth_all = float(np.mean(pct[valid] > 0))
                _crowd = float(np.mean(pct[valid] > 1.0))
            else:
                _breadth_all = _crowd = 0.5

            _breadth_now = float(np.mean(pct[valid] > 0)) if valid.any() else 0.5
            life_state = life.update(
                temp=float(regime.temp), breadth=_breadth_now,
                survival=_s_rate, survival_n=_s_total, capital=_cap_ratio,
            )
            life_series.append({"time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                                **life_state.to_dict()})
            # 阶段路径：只在阶段变化时记一条，供当日上下文沉淀用
            if life_state.phase and life_state.phase != _last_phase:
                _last_phase = life_state.phase
                phase_path.append({"time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                                   "phase": life_state.phase, "note": life_state.note})

            # 龙头代理：当日涨幅进入全池前 1% 且量比>1.5（无板块数据时的近似）
            leader_mask = np.zeros(n_code, dtype=bool)
            t_rar: List[float] = []
            base_mfe = float("nan")
            base_mae = float("nan")
            if v.sum() >= 20:
                thr = float(np.percentile(pct[v], 99.0))
                leader_mask = v & (pct >= max(thr, 3.0))
                _bm = (fut_max[v, t] / close[v] - 1.0) * 100.0
                _bn = (fut_min[v, t] / close[v] - 1.0) * 100.0
                if np.isfinite(_bm).any():
                    base_mfe = float(np.nanmean(_bm))
                if np.isfinite(_bn).any():
                    base_mae = float(np.nanmean(_bn))

            for i in range(n_code):
                if not candidate_mask[i] or not valid[i] or not new_bar[i, t] or prev_close[i] <= 0 or done[i]:
                    continue
                if (self.cfg.min_bars > 1 and np.searchsorted(
                        self._slice_day(codes[i], day)["ts"], int(clock[t]), side="right"
                    ) < self.cfg.min_bars):
                    continue
                if (launch_idx[i] < 0 and pct[i] < 0 and codes[i] not in focus_set
                        and codes[i] not in carried and (history is None or codes[i] not in history.latest)):
                    continue   # 未启动且无涨幅，跳过（省算力）；验收标的例外，便于诊断"为什么没抓到"

                price = float(close[i])
                vw = float(vwap[i])
                dh = float(day_high[i]) if not _isnan(day_high[i]) else price
                dl = float(day_low[i]) if not _isnan(day_low[i]) else price
                # 底台代理：当日最低与均价下方 1.5% 取高者，避免止损距离失真；
                # 若价格已跌破该代理，则不给底台（否则会误报"跌破底台"），交给偏离度处理。
                support_proxy = max(dl, vw * 0.985) if vw > 0 else dl
                if price <= support_proxy:
                    support_proxy = 0.0

                _vm = vol_mean20[i, t]
                vol_ratio = float(vol[i] / _vm) if _isfinite(_vm) and _vm > 0 else 1.0
                vol_ratio = max(0.2, min(8.0, vol_ratio))

                # --- 从 bar 推导的意愿代理（替代实时盘的攻角/意图分） ---
                _bars = self._slice_day(codes[i], day)
                _bar_i = int(np.searchsorted(_bars["ts"], int(clock[t]), side="right") - 1)
                _closes, _vols = _bars["close"], _bars["volume"]
                base_i = max(0, _bar_i - 5)
                ret5 = (price / float(_closes[base_i]) - 1.0) * 100.0 if _closes[base_i] > 0 else 0.0
                slope_proxy = _clamp(40.0 + ret5 * 25.0, 10.0, 100.0)
                vel_proxy = (price / float(_closes[max(0, _bar_i - 3)]) - 1.0) * 100.0 if _closes[max(0, _bar_i - 3)] > 0 else 0.0
                vwap_slope_5m_pct = intraday_vwap_slope_pct(_bars["vwap"], _bar_i)
                recent = _clean(_vols[max(0, _bar_i - 2): _bar_i + 1])
                older = _clean(_vols[max(0, _bar_i - 8): max(1, _bar_i - 2)])
                accel = (_mean_small(recent) / max(1e-9, _mean_small(older))) if recent and older else 1.0
                accel = max(0.3, min(3.0, accel))
                seg = _clean(_closes[max(0, _bar_i - 4): _bar_i + 1])
                if len(seg) >= 2:
                    up_n = sum(1 for a, b in zip(seg, seg[1:]) if b > a)
                    up_ratio_i = up_n / (len(seg) - 1)
                else:
                    up_ratio_i = 0.5
                intent_proxy = _clamp(50.0 + (accel - 1.0) * 40.0 + (up_ratio_i - 0.5) * 40.0, 15.0, 100.0)

                # --- 点火强度：与"安全度"分开的弹性指标 ---
                # 现有四轴偏"确认"（位置/承接），会把刚启动的票判成中庸；
                # 这里单独量化"量能扩张 + 波动扩张 + 突破前高 + 加速"。
                bar_vol_ratio = vol_ratio
                vol_exp = _clamp(bar_vol_ratio, 0.3, 5.0)
                _rb = rng_mean20[i, t]
                rng_now = (dh - dl) / max(1e-9, price)
                rng_base = float(_rb) / max(1e-9, price) if _isfinite(_rb) and _rb > 0 else rng_now
                rng_exp = _clamp(rng_now / max(1e-6, rng_base), 0.3, 5.0)
                _ph = prev_high20[i, t]
                breakout = 1.0 if (_isfinite(_ph) and price > float(_ph)) else 0.0
                accel_term = _clamp(vel_proxy / 1.5, -2.0, 3.0)
                ignition = _clamp(
                    30.0 + 18.0 * np.log2(vol_exp) + 12.0 * np.log2(rng_exp)
                    + 8.0 * accel_term + 22.0 * breakout, 0.0, 100.0
                )

                launch_ts = float(clock[launch_idx[i]]) if launch_idx[i] >= 0 else 0.0
                # 结构清晰度代理：最近 10 根 bar 中站上均价的比例
                # 注意：mat 初始为 NaN，窗口内可能整段缺失——必须按"清洗后"的长度判断，
                # 否则 _mean_small([]) 会返回 NaN 并把 NaN 传进 structure_clarity。
                _av = _clean(_bars["above_vwap"][max(0, _bar_i - 9): _bar_i + 1])
                _hold = _mean_small(_clean(_bars["above_vwap"][max(0, _bar_i - 6): _bar_i + 1])) if _av else 0.0
                clarity_proxy = _mean_small(_av) * 100.0 if _av else 0.0
                taker_proxy = float(mat["taker"][i, t]) if _isfinite(mat["taker"][i, t]) else 50.0
                bid_proxy = float(mat["bid"][i, t]) if _isfinite(mat["bid"][i, t]) else 50.0

                _dc = daily_ctx.get(codes[i]) or {}
                _ma5 = float(_dc.get("ma5", 0.0)); _ma10 = float(_dc.get("ma10", 0.0)); _ma20 = float(_dc.get("ma20", 0.0))
                _day_open = day_open_map.get(codes[i], price)
                _clock_time = time.localtime(int(clock[t]))
                _minute = _clock_time.tm_hour * 60 + _clock_time.tm_min
                _elapsed = min(120, max(0, _minute - 570)) + min(120, max(0, _minute - 780))
                _daily_volume = float(_dc.get("vol_ma5") or 0)
                _day_ratio = (float(mat["cum_vol"][i, t]) / _daily_volume * 240 / _elapsed
                              if _daily_volume > 0 and _elapsed > 0 else 0)
                if _day_ratio > 0:
                    eff_vol_ratio = max(0.2, min(8.0, float(_day_ratio)))
                else:
                    eff_vol_ratio = bar_vol_ratio

                ev = SignalEvent(
                    code=codes[i],
                    ts=float(clock[t]),
                    source="replay",
                    price=price,
                    vwap=vw,
                    base_support=support_proxy,
                    resistance=float(prev_high[i]) if prev_high[i] > price else 0.0,
                    day_high=dh,
                    day_low=dl,
                    pct=float(pct[i]),
                    vol_ratio=eff_vol_ratio,
                    turnover=0.0,
                    amount_wan=float(mat["cum_vol"][i, t] * price / 1e4),
                    taker_buy_ratio=max(30.0, min(85.0, taker_proxy)),
                    bid_pressure=max(35.0, min(90.0, bid_proxy)),
                    structure_clarity=clarity_proxy,
                    # 3 分钟 K 线的站上时间近似值；缺失 bar 不计入。
                    minutes_above_vwap=float(mat["minutes_above_vwap"][i, t]),
                    slope_score=slope_proxy,
                    intent_score=intent_proxy,
                    velocity_pct=vel_proxy,
                    segment_vol_inc=accel,
                    sector_resonance=(
                        100.0 * (
                            0.60 * sec_rank.get(_sm.get(codes[i]), 0.5)
                            + 0.40 * sec_breadth.get(_sm.get(codes[i]), 0.5)
                        )
                        if sec_index else 0.0
                    ),
                    is_leader=bool(leader_mask[i]),
                    ma5=_ma5,
                    ma10=_ma10,
                    ma20=_ma20,
                    ret5d=float(_dc.get("ret5d", 0.0)),
                    ret10d=float(_dc.get("ret10d", 0.0)),
                    ret20d=float(_dc.get("ret20d", 0.0)),
                    days_since_high=float(_dc.get("days_since_high", 0.0)),
                    limit_up_streak=float(_dc.get("limit_up_streak", 0.0)),
                    dist_ma20_pct=float(_dc.get("dist_ma20_pct", 0.0)),
                    vwap_5d=float(_dc.get("vwap5", 0.0)),
                    vwap_10d=float(vwap10_map.get(codes[i], 0.0)),
                    rs5=float(ret5_arr[i] - mkt_ret5) if _isfinite(ret5_arr[i]) else 0.0,
                    rs_day=float(pct[i] - mkt_pct),
                    launch_ts=launch_ts,
                    freshness_s=0.0,
                    trade_date=day,
                    extra={
                        "support_proxy": True, "replay": True, "has_rs": True,
                        "vwap_slope_5m_pct": vwap_slope_5m_pct,
                        "mkt_ret5": mkt_ret5,
                        "hunger": float(day_ctx.hunger) if day_ctx is not None else 1.0,
                        "ice_days": int(day_ctx.ice_days) if day_ctx is not None else 0,
                        "consensus": round(
                            0.5 * _breadth_all
                            + 0.3 * float(sec_breadth.get(_sm.get(codes[i]), 0.5) if sec_index else 0.5)
                            + 0.2 * _crowd, 3),
                    },
                )
                _rs5 = float(ret5_arr[i] - mkt_ret5) if _isfinite(ret5_arr[i]) else 0.0
                _vw10 = float(vwap10_map.get(codes[i], 0.0))

                # V2: 向量化计算自开盘 t>=1 起最低价悬空垫 (Zero-Touch Cushion)
                _cushion = 0.0
                if t >= 2 and mat["close"][i, 0] >= mat["vwap"][i, 0] * 0.999:
                    if mat["vwap"][i, t] >= mat["vwap"][i, 0] * 0.999:
                        cush_list = [
                            (mat["low"][i, k] - mat["vwap"][i, k]) / mat["vwap"][i, k] * 100.0
                            for k in range(1, t + 1)
                            if mat["vwap"][i, k] > 0
                        ]
                        if cush_list:
                            _cushion = min(cush_list)

                # 合并时钟间隔不均匀，按实际时间截取滚动悬空垫。
                #   必须跳过"首根有效 bar"：该根的 VWAP 就等于它自己的均价，low 必然 <= VWAP，
                #   悬空垫恒为负，留在窗口里会把整个滚动垫永久压成 0（正是原 bug 的另一种形态）。
                _cushion_roll = 0.0
                if t >= 2:
                    _fk = 0
                    for _k in range(t + 1):
                        if mat["vwap"][i, _k] > 0:
                            _fk = _k
                            break
                    _s0 = max(_fk + 1, int(np.searchsorted(clock, clock[t] - STRUCT_CUSHION_MINUTES * 60, side="left")))
                    _roll = [
                        (mat["low"][i, k] - mat["vwap"][i, k]) / mat["vwap"][i, k] * 100.0
                        for k in range(_s0, t + 1)
                        if mat["vwap"][i, k] > 0
                    ]
                    _cushion_roll = min(_roll) if _roll else _cushion
                _cushion_now = (
                    (price - float(mat["vwap"][i, t])) / float(mat["vwap"][i, t]) * 100.0
                    if float(mat["vwap"][i, t]) > 0 else 0.0
                )

                # 结构时间轴：回放与实盘同一套状态机，保证"实盘看到的"就是"回放验证的"
                _tl = struct_timeline.update(
                    code=codes[i],
                    ts=float(clock[t]),
                    price=price,
                    vwap=vw,
                    hi_pre1=float(_dc.get("hi_pre1") or 0.0),
                    close_pre1=float(_dc.get("close_pre1") or 0.0),
                    cushion_roll=_cushion_roll,
                    cushion_now=_cushion_now,
                    # 结构资格严格口径（与实盘 shadow 同构）：只认 is_structure_prejudged
                    prejudged=bool(_dc.get("is_structure_prejudged")),
                )

                _pat_early = detect_patterns(
                    price=price, day_open=_day_open,
                    ma5=_ma5, ma10=_ma10, ma20=_ma20,
                    pct=float(pct[i]), ret_std20=float(_dc.get("ret_std20", 0.0)),
                    vol_ratio=eff_vol_ratio, rs5=_rs5,
                    mkt_ret5=mkt_ret5, is_leader=bool(leader_mask[i]),
                    vwap10=_vw10,
                    vol_dry=float(_dc.get("vol_dry", 1.0) or 1.0),
                    prev_pct=float(_dc.get("prev_pct", 0.0) or 0.0),
                    is_box10_ready=bool(_dc.get("is_box10_ready")),
                    hi_10d=float(_dc.get("hi_10d") or 0.0),
                    hi_pre1=float(_dc.get("hi_pre1") or 0.0),
                    min_vwap_cushion=float(_cushion),
                    is_structure_prejudged=bool(_dc.get("is_structure_prejudged")),
                    close_over_vwap10=bool(_dc.get("close_over_vwap10")),
                    vwap10_touch_count=int(_dc.get("vwap10_touch_count") or 0),
                    cushion_roll=_cushion_roll,
                    struct_status=_tl.status,
                )
                patterns = list(_pat_early)
                historical_context = dict(history.latest.get(codes[i], {})) if history is not None else {}
                _rv3, _rv5 = rolling_vwaps(_dc, vw, float(mat["cum_vol"][i, t]))
                if _dc.get("vwap_observed_days", 0) >= 5 and counter_reclaim(price, vw, _rv3,
                                   _rv5, float(_dc.get("close_pre1") or 0),
                                   float(pct[i]), mkt_median_pct,
                                   ev.sector_resonance, _day_ratio, vel_proxy,
                                   _hold,
                                   sec_strength.get(_sm.get(codes[i])) if sec_index else None):
                    patterns.append(PATTERN_COUNTER_RECLAIM)
                    reclaim_first.setdefault(codes[i], float(clock[t]))
                elif (codes[i] in reclaim_first and vel_proxy >= -0.3 and _av
                      and _hold >= 0.7
                      and counter_reclaim(price, vw, _rv3, _rv5, float(_dc.get("close_pre1") or 0),
                                          float(pct[i]), mkt_median_pct,
                                          ev.sector_resonance, _day_ratio, 0.001,
                                          _hold,
                                          sec_strength.get(_sm.get(codes[i])) if sec_index else None)):
                    patterns.append(PATTERN_COUNTER_HOLD)
                if codes[i] in focus_set:
                    focus_trace.setdefault(codes[i], []).append({
                        "time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                        "price": round(price, 3), "pct": round(float(pct[i]), 2),
                        "vwap": round(vw, 3), "vwap3": round(_rv3, 3), "vwap5": round(_rv5, 3),
                        "market_pct": round(mkt_median_pct, 2) if mkt_median_pct is not None else None,
                        "sector_resonance": round(ev.sector_resonance, 1), "vol_ratio": round(_day_ratio, 2),
                        "sector_pct": round(sec_strength[_sm.get(codes[i])], 2) if sec_index and _sm.get(codes[i]) in sec_strength else None,
                        "velocity": round(vel_proxy, 2),
                        "hold_ratio": round(_hold, 2) if _av else None,
                        "reclaim": PATTERN_COUNTER_RECLAIM in patterns,
                    })

                # 潜伏池：大盘在跌、它在悄悄抗跌（涨幅还不大），先记下来
                if mkt_ret5 < -0.3 and _rs5 >= 1.0 and float(pct[i]) < 3.0:
                    latent.setdefault(codes[i], float(clock[t]))

                # 潜伏转突破：曾在下跌中抗跌，现在站上 10 日 VWAP，且间隔 <=60 分钟
                _lt = latent.get(codes[i])
                if (_lt is not None and _vw10 > 0 and price > _vw10
                        and 0 <= (float(clock[t]) - _lt) <= 3600):
                    if PATTERN_LATENT_BREAK not in patterns:
                        patterns.append(PATTERN_LATENT_BREAK)

                # 领先度：板块内第几个启动 / 落后首动多久 / 是否夺旗
                _sector = _sm.get(codes[i]) if sec_index else ""
                _lead = sector_clock.observe(
                    code=codes[i], sector=_sector, ts=float(clock[t]),
                    pct=float(pct[i]),
                    breakout=("突破10日VWAP" in patterns) or bool(
                        np.isfinite(prev_high20[i, t]) and price > float(prev_high20[i, t])
                    ),
                    is_prime_leader=False,  # 与实盘同构：坚决先传 False 消除自证循环
                )

                ev.extra = dict(ev.extra or {})
                ev.extra["bar_vol_ratio"] = round(bar_vol_ratio, 3)
                ev.extra.update(_lead.to_dict())
                raw_lead_label = _lead.label
                lead_gap_min = float(_lead.lead_gap_min)

                if _dc:
                    from ats.fusion.context import STRUCTURE_FIELDS
                    for k in STRUCTURE_FIELDS:
                        if k in _dc:
                            ev.extra[k] = _dc[k]
                if "结构预判验证" in patterns:
                    ev.extra["structure_confirmed"] = True

                # K2 操盘手优化：与实盘 shadow.py 100% 同构判定总龙头 (排除跟风与板块唯一性)
                prev_strong = bool(_dc.get("prev_strong_vwap") or ev.extra.get("prev_strong_vwap"))
                today_strong = bool(float(pct[i]) > 0 and price >= vw * 0.998)
                _is_prime, lead_label_final = resolve_prime_leader(
                    code=codes[i],
                    sector=_sector,
                    prev_strong=prev_strong,
                    today_strong=today_strong,
                    raw_lead_label=raw_lead_label,
                    lead_gap_min=lead_gap_min,
                    prime_leader_by_sector=prime_leader_by_sector,
                    lock=None,
                )
                ev.extra["is_prime_leader"] = _is_prime
                ev.extra["lead_label"] = lead_label_final

                ev.extra["patterns"] = list(patterns)
                # 结构时间轴状态同步进 extra，引擎据此决定"保底/降档/剔除"
                ev.extra["struct_status"] = _tl.status
                ev.extra["struct_confirm_n"] = _tl.confirm_n
                ev.extra["struct_break_n"] = _tl.break_n
                ev.extra["struct_reason"] = _tl.reason
                ev.extra["struct_cushion_roll"] = _tl.cushion_roll
                ev.extra["struct_drawdown_pct"] = _tl.drawdown_pct

                if lead_label_final in (LABEL_VANGUARD, LABEL_FLAG):
                    vwatch.register(codes[i], _sector, float(clock[t]), price, _vw10)

                _ps = pattern_score(patterns)
                _floor = compute_tier_floor(
                    patterns=patterns,
                    struct_status=_tl.status,
                    is_prime=_is_prime,
                    is_leader=bool(leader_mask[i]),
                    lead_label=lead_label_final,
                    ps=_ps,
                    struct_floor_enabled=bool(self.cfg.struct_floor),
                    pattern_floor_enabled=bool(self.cfg.pattern_floor),
                    max_struct_floor_tier=getattr(self.engine, "max_struct_floor_tier", 4),
                )
                decision = self.engine.evaluate(
                    ev, regime, now=float(clock[t]), tier_floor=_floor
                )
                if PATTERN_LATENT_BREAK in patterns and decision.tier < 2:
                    try:
                        ev2 = replace(ev, launch_ts=float(clock[t]) - 300.0)
                        d2 = self.engine.evaluate(ev2, regime, now=float(clock[t]))
                        if d2.tier > decision.tier:
                            decision = d2
                    except Exception:
                        pass

                # 千金买马骨：没有明确异动形态的，最多给到 L2
                if self.cfg.require_pattern and decision.tier >= 3 and not patterns:
                    decision = self.engine.evaluate(ev, regime, now=float(clock[t]), tier_cap=2)

                launch_signal = classify_launch(
                    ev, day_open=_day_open,
                    prev_low=float(_dc.get("lo_pre1", 0.0) or 0.0),
                    prev_high=float(_dc.get("hi_pre1", 0.0) or 0.0),
                    prejudged=bool(_dc.get("is_structure_prejudged")),
                    struct_status=_tl.status,
                )
                if launch_signal:
                    launch_shape_evaluations += 1
                    launch_checks = {
                        "price_above_vwap10": price >= ev.vwap_10d,
                        "price_above_intraday_vwap": price >= vw,
                        "bias_0_to_2_5pct": 0.0 <= launch_signal["bias_pct"] <= 2.5,
                        "vwap10_bias_0_to_2_5pct": 0.0 <= launch_signal["vwap10_bias_pct"] <= 2.5,
                        "pct_0_to_7": 0.0 <= ev.pct <= 7.0,
                        "sector_resonance_58_plus": ev.sector_resonance >= 58.0,
                        "volume_ratio_1_5_plus": ev.vol_ratio >= 1.5,
                        "volume_ratio_2_plus": ev.vol_ratio >= 2.0,
                        "velocity_0_2_plus": ev.velocity_pct >= 0.2,
                        "vwap_slope_positive": (
                            vwap_slope_5m_pct is not None and vwap_slope_5m_pct > 0.0
                        ),
                    }
                    for check_name, passed in launch_checks.items():
                        launch_check_counts[check_name] = launch_check_counts.get(check_name, 0) + int(passed)
                    if launch_signal["status"] == "CONFIRMED":
                        launch_shape_confirmed_evaluations += 1
                    launch_type = launch_signal["type"]
                    launch_key = (codes[i], launch_type)
                    launch_item = {
                        "day": day,
                        "code": codes[i],
                        "name": name_of(codes[i]),
                        "type": launch_type,
                        "label": launch_signal["label"],
                        "time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                        "ts": int(clock[t]),
                        "entry": round(price, 3),
                        "vwap10": launch_signal["vwap10"],
                        "vwap_slope_5m_pct": launch_signal["vwap_slope_5m_pct"],
                        "bias_pct": launch_signal["bias_pct"],
                        "vwap10_bias_pct": launch_signal["vwap10_bias_pct"],
                        "sector_resonance": launch_signal["sector_resonance"],
                        "vol_ratio": launch_signal["vol_ratio"],
                        "velocity_pct": launch_signal["velocity_pct"],
                        "status": launch_signal["status"],
                        "reason": launch_signal["reason"],
                        "tier": int(decision.tier),
                        "coverage": round(float(decision.coverage or 0.0), 3),
                        "provisional": bool(decision.provisional),
                        "veto": str(decision.veto_reason or ""),
                        "sector": _sm.get(codes[i]) if sec_index else "",
                        "_code_index": i,
                        "_bar_index": _bar_i,
                    }
                    launch_watch_first.setdefault(launch_key, launch_item)
                    if launch_signal["status"] == "CONFIRMED":
                        launch_confirmed_first.setdefault(launch_key, launch_item)
                        allowed = bool(
                            decision.tier >= 2 and not decision.veto_reason
                            and not decision.provisional and decision.coverage >= 0.70
                        )
                        if allowed:
                            launch_signal["permission"] = "MANUAL_CONFIRM"
                            if launch_key not in launch_alert_seen:
                                launch_alert_seen.add(launch_key)
                                launch_alerts.append(dict(launch_item, permission="MANUAL_CONFIRM"))
                        else:
                            launch_signal["permission"] = "WATCH"
                            launch_signal["reason"] += "；待L2及数据覆盖门禁确认"

                # ---- 赛马跟踪：把这根 bar 接进这只票的历史（带上旧信号）----
                # 注意：无论是否被否决、是否达到记录门槛，都要更新，
                # 否则"被否决一次就永久失联"，正是之前召回上不去的根因。
                _traps, _grisk = [], 0.0
                if race is not None:
                    _before = race.get(codes[i])
                    _prev_stage = _before.stage if _before is not None else ""
                    # 诱多陷阱 + 跨日风险（昨日大涨/长上影/收在低位）
                    _traps = detect_traps(
                        price=price, prev_close=float(prev_close[i]), day_open=_day_open,
                        day_high=dh, vwap=vw, pct=float(pct[i]),
                        prev_pct=float(_dc.get("prev_pct", 0.0) or 0.0), vol_ratio=vol_ratio,
                    )
                    _grisk, _gnotes = cross_day_risk(
                        prev_pct=float(_dc.get("prev_pct", 0.0) or 0.0),
                        prev_close_pos=float(_dc.get("prev_close_pos", 0.5) or 0.5),
                        prev_upper_shadow=float(_dc.get("prev_upper_shadow", 0.0) or 0.0),
                        ret5d=float(_dc.get("ret5d", 0.0) or 0.0),
                        prev_amp=float(_dc.get("prev_amp", 0.0) or 0.0),
                    )
                    _st = race.update(
                        code=codes[i], ts=float(clock[t]), price=price, pct=float(pct[i]),
                        vwap10=_vw10, vwap=vw, vol_ratio=vol_ratio,
                        tier=decision.tier, rar=decision.rar, patterns=patterns, day=day,
                        anomaly=bool(patterns) or decision.tier >= 2,
                        traps=_traps, gap_risk=_grisk, risk_notes=_gnotes,
                        consensus=(0.5 * _breadth_all
                                   + 0.3 * float(sec_breadth.get(_sm.get(codes[i]), 0.5) if sec_index else 0.5)
                                   + 0.2 * _crowd),
                        temp=regime.temp,
                        lead_label=_lead.label, lead_score=_lead.score,
                        phase=(life_state.phase if life_state is not None else ""),
                        allow_entry=(life_state.allow_entry if life_state is not None else True),
                    )
                    if _st.stage == STAGE_ENTER and _prev_stage != STAGE_ENTER:
                        _fm = fut_max[i, t]
                        _fn = fut_min[i, t]
                        _row = _st.to_dict()
                        _row.update({
                            "ts": int(clock[t]),
                            "enter_time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                            "enter_price": round(float(price), 3),
                            "enter_pct": round(float(pct[i]), 2),
                            "name": name_of(codes[i]),
                            "mfe": round((float(_fm) / price - 1.0) * 100.0, 2) if np.isfinite(_fm) else 0.0,
                            "mae": round((float(_fn) / price - 1.0) * 100.0, 2) if np.isfinite(_fn) else 0.0,
                            "close_ret": round(
                                (float(mat["close"][i, -1]) / price - 1.0) * 100.0, 2
                            ) if np.isfinite(mat["close"][i, -1]) else 0.0,
                            "day_close": round(float(mat["close"][i, -1]), 3) if np.isfinite(mat["close"][i, -1]) else 0.0,
                            "day_close_pct": round(
                                (float(mat["close"][i, -1]) / float(prev_close[i]) - 1.0) * 100.0, 2
                            ) if (np.isfinite(mat["close"][i, -1]) and prev_close[i] > 0) else round(float(pct[i]), 2),
                            "sector": _sm.get(codes[i]) if sec_index else "",
                            "theme": max(_tm.get(codes[i]) or [""], key=lambda x: theme_rank.get(x, 0.0)) if theme_index else "",
                            "theme_rank": round(max([theme_rank.get(x, 0.5) for x in _tm.get(codes[i])] or [0.5]), 2) if theme_index else 0.0,
                            "sector_rank": round(float(sec_rank.get(_sm.get(codes[i]), 0.5)), 2) if sec_index else 0.0,
                            "structure": classify_structure(_dc, price, float(pct[i])),
                            "session": "AM" if time.localtime(int(clock[t])).tm_hour < 13 else "PM",
                            "consensus": round(
                                0.5 * _breadth_all
                                + 0.3 * float(sec_breadth.get(_sm.get(codes[i]), 0.5) if sec_index else 0.5)
                                + 0.2 * _crowd, 3),
                            "lead_value": round(
                                leadership_value(
                                    regime.temp,
                                    0.5 * _breadth_all
                                    + 0.3 * float(sec_breadth.get(_sm.get(codes[i]), 0.5) if sec_index else 0.5)
                                    + 0.2 * _crowd,
                                ), 3),
                            "temp": round(regime.temp, 1),
                            "ice_days": int(day_ctx.ice_days) if day_ctx is not None else 0,
                            "hunger": round(float(day_ctx.hunger), 3) if day_ctx is not None else 1.0,
                            "ctx": day_ctx.label() if day_ctx is not None else "",
                            "lead_label": lead_label_final,
                            "lead_score": round(_lead.score, 1),
                            "lead_rank": _lead.rank,
                            "lead_gap_min": round(_lead.lead_gap_min, 1),
                            "is_flag": bool(_lead.is_flag),
                            "sector_n": _lead.sector_n,
                            "phase": life_state.phase if life_state is not None else "",
                            "survival": round(_s_rate, 2),
                            "capital": round(_cap_ratio, 2),
                        })
                        entries.append(_row)
                eval_count += 1
                t_rar.append(decision.rar)
                if len(rar_samples) < 50000:
                    rar_samples.append(decision.rar)

                # 验收标的诊断：即使被否决也要留下最高分与原因，用来回答"为什么没抓到"
                if codes[i] in focus_set:
                    prev_diag = focus_diag.get(codes[i])
                    if prev_diag is None or decision.rar > prev_diag["max_rar"]:
                        focus_diag[codes[i]] = {
                            "max_rar": round(decision.rar, 2),
                            "time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                            "tier": decision.tier,
                            "tier_name": decision.tier_name,
                            "veto": decision.veto_reason,
                            "pct": round(float(pct[i]), 2),
                            "axes": decision.axes.to_dict(),
                            "temp": round(regime.temp, 1),
                            "flip": regime.flip_state,
                        }

                if self.cfg.first_only and decision.tier >= 2:
                    done[i] = True

                if collect_only:
                    continue

                strategy_evidence = build_observation_evidence(
                    {"ts": float(clock[t])}, {"_observation_daily_context": {"asof_day": day, "values": _dc}},
                    float(clock[t]), day, "replay_minute_proxy", today_vwap=vw,
                    today_volume=float(mat["cum_vol"][i, t]))
                if (decision.tier < self.cfg.record_tier_min and not historical_context and codes[i] not in carried and codes[i] not in reclaim_first
                        and not ({PATTERN_COUNTER_RECLAIM, PATTERN_COUNTER_HOLD} & set(patterns))
                        and not observation_reason(strategy_evidence)):
                    key = decision.veto_reason.split("(")[0] if decision.veto_reason else "RAR不足"
                    veto_counts[key] = veto_counts.get(key, 0) + 1
                    continue
                if len(records) >= self.cfg.max_records:
                    dropped_records += 1
                    continue

                fm = fut_max[i, t]
                fn = fut_min[i, t]
                mfe = (float(fm) / price - 1.0) * 100.0 if np.isfinite(fm) else 0.0
                mae = (float(fn) / price - 1.0) * 100.0 if np.isfinite(fn) else 0.0
                close_ret = (float(mat["close"][i, -1]) / price - 1.0) * 100.0 if not np.isnan(mat["close"][i, -1]) else 0.0
                excess = mfe - base_mfe if np.isfinite(base_mfe) else 0.0

                # 🌟 自动后验能力：计算当日最终收盘价与最终收盘涨跌幅 (终收%)
                _last_c = float(mat["close"][i, -1]) if not np.isnan(mat["close"][i, -1]) else 0.0
                _p_close = float(prev_close[i]) if prev_close[i] > 0 else 0.0
                if _p_close > 0 and _last_c > 0:
                    day_close_pct = (_last_c / _p_close - 1.0) * 100.0
                else:
                    day_close_pct = float(pct[i]) + close_ret

                records.append(
                    {
                        "ts": int(clock[t]),
                        "day": day,
                        "time": time.strftime("%H:%M", time.localtime(int(clock[t]))),
                        "code": codes[i],
                        "name": name_of(codes[i]),
                        "tier": decision.tier,
                        "tier_name": decision.tier_name,
                        "rar": round(decision.rar, 2),
                        "axes": decision.axes.to_dict(),
                        "size_pct": decision.size_pct,
                        "entry": round(price, 3),
                        "entry_lo": round(float((decision.entry or {}).get("price_lo") or 0.0), 3),
                        "entry_hi": round(float((decision.entry or {}).get("price_hi") or 0.0), 3),
                        "stop": decision.stop.get("price", 0.0),
                        "age_min": round(decision.age_min, 1),
                        "temp": round(regime.temp, 1),
                        "flip": regime.flip_state,
                        "pct": round(float(pct[i]), 2),
                        "day_close": round(_last_c, 3),
                        "day_close_pct": round(day_close_pct, 2),
                        "mfe": round(mfe, 2),
                        "mae": round(mae, 2),
                        "close_ret": round(close_ret, 2),
                        "base_mfe": round(base_mfe, 2) if np.isfinite(base_mfe) else 0.0,
                        "excess": round(excess, 2),
                        "ignition": round(ignition, 1),
                        "patterns": patterns,
                        "launch_signal": dict(launch_signal) if launch_signal else {},
                        "vwap_slope_5m_pct": round(vwap_slope_5m_pct, 4) if vwap_slope_5m_pct is not None else None,
                        "production_history": historical_context,
                        "carried_observation": codes[i] in carried,
                        "observation_evidence": strategy_evidence,
                        "counter_reclaim_first_ts": reclaim_first.get(codes[i]),
                        "reclaim_detail": {
                            "vwap": round(vw, 3),
                            "vwap3": round(_rv3, 3), "vwap5": round(_rv5, 3),
                            "market_pct": round(mkt_median_pct, 2) if mkt_median_pct is not None else None,
                            "sector_pct": round(sec_strength[_sm.get(codes[i])], 2) if sec_index and _sm.get(codes[i]) in sec_strength else None,
                            "vol_ratio": round(_day_ratio, 2), "velocity": round(vel_proxy, 2), "hold_ratio": round(_hold, 2),
                        } if codes[i] in reclaim_first else {},
                        "structure": classify_structure(_dc, price, float(pct[i])),
                        "sector": _sm.get(codes[i]) if sec_index else "",
                        "theme": max(_tm.get(codes[i]) or [""], key=lambda t: theme_rank.get(t, 0.0)) if theme_index else "",
                        "theme_rank": round(max([theme_rank.get(t, 0.5) for t in _tm.get(codes[i])] or [0.5]), 2) if theme_index else 0.0,
                        "sector_rank": round(float(sec_rank.get(_sm.get(codes[i]), 0.5)), 2) if sec_index else 0.0,
                        "below_vwap10": bool(_vw10 > 0 and price < _vw10),
                        "dist_ma20": round(float(_dc.get("dist_ma20_pct", 0.0) or 0.0), 2),
                        "vol_dry": round(float(_dc.get("vol_dry", 1.0) or 1.0), 3),
                        "above_vwap": bool(vw > 0 and price >= vw),
                        "pullback_pct": round((dh - price) / price * 100.0, 2) if price > 0 else 0.0,
                        "session": "AM" if time.localtime(int(clock[t])).tm_hour < 13 else "PM",
                        "pattern_score": round(pattern_score(patterns), 1),
                        "leader": bool(leader_mask[i]),
                        "veto": decision.veto_reason,
                        "track_stage": race.get(codes[i]).stage if race is not None and race.get(codes[i]) else "",
                        "persist": race.get(codes[i]).persist if race is not None and race.get(codes[i]) else 0.0,
                        "attach_n": race.get(codes[i]).evidence_count() if race is not None and race.get(codes[i]) else 0,
                        "first_pct": round(race.get(codes[i]).first_pct, 2) if race is not None and race.get(codes[i]) else 0.0,
                        "chain": race.get(codes[i]).chain() if race is not None and race.get(codes[i]) else "",
                        "traps": _traps,
                        "gap_risk": round(_grisk, 1),
                        "lead_value": round(leadership_value(
                            regime.temp,
                            0.5 * _breadth_all
                            + 0.3 * float(sec_breadth.get(_sm.get(codes[i]), 0.5) if sec_index else 0.5)
                            + 0.2 * _crowd,
                        ), 3),
                        "hunger": float(day_ctx.hunger) if day_ctx is not None else 1.0,
                        "ice_days": int(day_ctx.ice_days) if day_ctx is not None else 0,
                        "consensus": round(
                            0.5 * _breadth_all
                            + 0.3 * float(sec_breadth.get(_sm.get(codes[i]), 0.5) if sec_index else 0.5)
                            + 0.2 * _crowd, 3),
                        "ice_days": int(day_ctx.ice_days) if day_ctx is not None else 0,
                        "hunger": round(float(day_ctx.hunger), 3) if day_ctx is not None else 1.0,
                        "ctx": day_ctx.label() if day_ctx is not None else "",
                        "lead_label": lead_label_final,
                        "lead_score": round(_lead.score, 1),
                        "lead_rank": _lead.rank,
                        "lead_gap_min": round(_lead.lead_gap_min, 1),
                        "is_flag": bool(_lead.is_flag),
                        "sector_n": _lead.sector_n,
                        # 结构时间轴（与实盘 shadow 落盘同构）
                        "struct_status": _tl.status,
                        "struct_confirm_n": int(_tl.confirm_n),
                        "struct_break_n": int(_tl.break_n),
                        "struct_reason": _tl.reason,
                        "struct": {
                            "status": _tl.status,
                            "label": STATUS_LABEL.get(_tl.status, _tl.status),
                            "confirm_n": int(_tl.confirm_n),
                            "break_n": int(_tl.break_n),
                            "cushion_roll": round(float(_tl.cushion_roll), 2),
                            "cushion_now": round(float(_tl.cushion_now), 2),
                            "drawdown_pct": round(float(_tl.drawdown_pct), 2),
                            "reason": _tl.reason,
                            # 结构底色来源：复盘时必须能回答"它凭什么算结构候选"
                            "is_structure_prejudged": 1 if bool(_dc.get("is_structure_prejudged")) else 0,
                            "close_over_vwap10": 1 if bool(_dc.get("close_over_vwap10")) else 0,
                            "wash_quality": 1 if bool(_dc.get("wash_quality")) else 0,
                            "prev_strong_vwap": 1 if bool(_dc.get("prev_strong_vwap")) else 0,
                        },
                        "phase": life_state.phase if life_state is not None else "",
                        "survival": round(_s_rate, 2),
                        "capital": round(_cap_ratio, 2),
                    }
                )

            if day_ctx is not None:
                if t == 0:
                    day_ctx.temp_open = float(regime.temp)
                day_ctx.temp_min = min(day_ctx.temp_min if t else float(regime.temp), float(regime.temp))
                day_ctx.temp_max = max(day_ctx.temp_max if t else float(regime.temp), float(regime.temp))
                day_ctx.temp_close = float(regime.temp)
                day_ctx.stage = regime.stage
                if valid.any():
                    day_ctx.breadth = float(np.mean(pct[valid] > 0))

            if t_rar:
                self._rar_by_t[int(clock[t])] = t_rar

            if progress is not None:
                progress(t + 1, n_t)

        # 收盘落盘：市场上下文（供次日算"冰点第几天"）
        if self.cfg.persist_context and mkt_hist is not None and day_ctx is not None:
            try:
                mkt_hist.record(day_ctx)
                mkt_hist.save()
            except Exception as exc:
                logger.warning("[replay] 保存市场上下文失败：%s", exc)

        # 收盘落盘：当日实盘上下文快照（阶段路径 / 资金 / 先锋 / 入局计数）。
        # 回放也沉淀，这样"缺失重建"和"上下文交接"在离线环境里同样可验证。
        if self.cfg.persist_context and not collect_only:
            try:
                from ats.fusion.session_ctx import SessionContextStore, ledger_summary

                SessionContextStore().close_day(
                    day,
                    temp_records=None,
                    tracker=race,
                    mkt_hist=mkt_hist,
                    phase_path=phase_path,
                    capital_ratio=float(_cap_ratio),
                    amount_wan=None,
                    vanguard_survival=float(_s_rate),
                    vanguard_n=int(_s_total),
                    ledger=ledger_summary(day),
                )
            except Exception as exc:
                logger.warning("[replay] 保存当日上下文失败：%s", exc)

        # 收盘落盘：明天不是新的一天
        if self.cfg.persist_context and race is not None and self.cfg.state_path:
            try:
                race.save(self.cfg.state_path)
            except Exception as exc:
                logger.warning("[replay] 保存跟踪状态失败：%s", exc)

        # 后验只在信号决策结束后计算；分类器只读取当时及更早的分钟 bar。
        launch_signals: List[Dict[str, Any]] = []
        first_alert_ts: Dict[Tuple[str, str], int] = {}
        for item in launch_alerts:
            code_i = int(item.pop("_code_index"))
            bar_i = int(item.pop("_bar_index"))
            series = self._slice_day(item["code"], day)
            outcome = _forward_close_outcome(
                series["close"], bar_i, float(item["entry"]), launch_horizon_bars
            ) if series is not None else {"known": False}
            item["outcome"] = outcome
            launch_signals.append(item)
            alert_key = (item["code"], item["type"])
            first_alert_ts[alert_key] = min(
                int(item["ts"]), first_alert_ts.get(alert_key, int(item["ts"]))
            )

        opportunities: List[Dict[str, Any]] = []
        for shape_key, item in launch_watch_first.items():
            i = int(item["_code_index"])
            bar_i = int(item["_bar_index"])
            code = item["code"]
            series = self._slice_day(code, day)
            if series is None:
                continue
            outcome = _forward_close_outcome(
                series["close"], bar_i, float(item["entry"]), launch_horizon_bars
            )
            if not outcome.get("known") or not outcome.get("follow_through"):
                continue
            target_bar = int(outcome.get("target_bar") or 0)
            target_i = bar_i + target_bar
            target_ts = int(series["ts"][target_i]) if target_i < len(series["ts"]) else 0
            alert_ts = first_alert_ts.get(shape_key, 0)
            opportunities.append({
                "code": code,
                "type": item["type"],
                "time": item["time"],
                "target_ts": target_ts,
                "captured": bool(alert_ts and alert_ts <= target_ts),
            })
        missed = [
            {
                "code": row["code"], "type": row["type"], "opportunity_time": row["time"],
                "reason": (
                    "融合梯度否决：{}".format(confirmed["veto"])
                    if confirmed and confirmed.get("veto") else
                    "融合级别/覆盖未达 L2 门槛"
                    if confirmed and (confirmed.get("tier", 0) < 2 or confirmed.get("coverage", 0.0) < 0.70 or confirmed.get("provisional")) else
                    "人工许可晚于后验 +2% 时点"
                    if confirmed else "量能、加速、VWAP 斜率或结构确认条件未齐"
                ),
            }
            for row in opportunities if not row["captured"]
            for confirmed in [launch_confirmed_first.get((row["code"], row["type"]))]
        ]
        missed_by_reason: Dict[str, int] = {}
        for row in missed:
            reason = row["reason"]
            missed_by_reason[reason] = missed_by_reason.get(reason, 0) + 1
        known_alerts = [row for row in launch_signals if row["outcome"].get("known")]
        fp_n = sum(1 for row in known_alerts if not row["outcome"].get("follow_through"))
        hit_n = sum(1 for row in known_alerts if row["outcome"].get("follow_through"))
        captured_n = sum(1 for row in opportunities if row["captured"])
        launch_counts = {
            "universe_codes": n_code,
            "scanned_codes": int(candidate_mask.sum()),
            "shape_watch_first": len(launch_watch_first),
            "confirmed_shape_first": len(launch_confirmed_first),
            "shape_evaluations": launch_shape_evaluations,
            "shape_confirmed_evaluations": launch_shape_confirmed_evaluations,
            "confirmation_check_pass_counts": launch_check_counts,
            "first_watch_examples": [
                {key: value for key, value in row.items() if not key.startswith("_")}
                for row in list(launch_watch_first.values())[:10]
            ],
            "manual_alerts": len(launch_signals),
            "l2_alerts": sum(1 for row in launch_signals if row["tier"] == 2),
            "l3_plus_alerts": sum(1 for row in launch_signals if row["tier"] >= 3),
            "follow_through": hit_n,
            "false_positives": fp_n,
            "known_alerts": len(known_alerts),
            "false_positive_rate": round(fp_n / len(known_alerts), 3) if known_alerts else None,
            "unknown_horizon": len(launch_signals) - len(known_alerts),
            "positive_opportunities": len(opportunities),
            "captured_opportunities": captured_n,
            "missed_opportunities": len(missed),
            "missed_by_reason": missed_by_reason,
            "opportunity_recall": round(captured_n / len(opportunities), 3) if opportunities else None,
            "missed_examples": missed[:30],
            "criterion": "A/B首个结构观察后20根3分钟收盘先触及+2%且未先触及-1%; 正机会限于A/B结构观察样本",
            "future_data_role": "仅用于 outcome/漏报标签，未输入信号分类或融合梯度",
        }

        stats = summarize_tiers(records)
        self._last_rar_samples = rar_samples

        # ---- T+1 订单与持仓模拟（买入当日不可卖）----
        focus_all = [str(c).strip().zfill(6) for c in list(focus) + list(self.cfg.focus_codes)]
        orders: List[Any] = []
        trades: List[Any] = []
        trade_stats: Dict[str, Any] = {}
        if not collect_only and records:
            try:
                decisions = [
                    {
                        "code": r["code"],
                        "ts": r["ts"],
                        "tier": r["tier"],
                        "rar": r["rar"],
                        "size_pct": r["size_pct"],
                        "stop": r["stop"],
                        "entry_price": r["entry"],
                        "entry": {"price_lo": r.get("entry_lo"), "price_hi": r.get("entry_hi")},
                    }
                    for r in records
                ]
                sim = T1Simulator(self.cache, self.days())
                orders, trades = sim.simulate(
                    decisions,
                    hold_days=self.cfg.hold_days,
                    target_pct=self.cfg.target_pct,
                    max_per_day=self.cfg.max_positions_per_day,
                    focus_codes=tuple(focus_all),
                    fill_mode=self.cfg.fill_mode,
                )
                trade_stats = summarize_trades(trades)
            except Exception as exc:
                logger.debug("[replay] T+1 模拟失败: %s", exc)

        focus_all = [str(c).strip().zfill(6) for c in list(focus) + list(self.cfg.focus_codes)]
        meta = {
            "day": day,
            "codes": int(candidate_mask.sum()),
            "candidate_codes": [codes[i] for i in np.flatnonzero(candidate_mask)],
            "initial_candidate_codes": sorted(initial_candidates),
            "candidate_activation": candidate_activation,
            "market_codes": n_code,
            "bars": n_t,
            "evaluations": eval_count,
            "records": len(records),
            "records_truncated": dropped_records,
            "focus": list(dict.fromkeys(focus_all)),
            "focus_diag": focus_diag,
            "focus_trace": focus_trace,
            "production_history": history.stats if history is not None else {"enabled": False},
            "rar_dist": {
                "p50": round(float(np.percentile(rar_samples, 50)), 1) if rar_samples else 0.0,
                "p90": round(float(np.percentile(rar_samples, 90)), 1) if rar_samples else 0.0,
                "p98": round(float(np.percentile(rar_samples, 98)), 1) if rar_samples else 0.0,
                "max": round(float(np.max(rar_samples)), 1) if rar_samples else 0.0,
            },
            "veto_counts": dict(sorted(veto_counts.items(), key=lambda x: -x[1])[:10]),
            "cache_path": default_cache_path(),
            "orders": len(orders),
            "orders_filled": sum(1 for o in orders if o.status == "FILLED"),
            "trades": len(trades),
            "trade_stats": trade_stats,
            "entries": len(entries),
            "launch_validation": launch_counts,
            "entries_detail": entries,
            "evictions": [e for e in (race.events()[_ev0:] if race is not None else []) if e.get("kind") == STAGE_EVICT],
            "t1_decisions": [e for e in (race.events()[_ev0:] if race is not None else []) if e.get("kind") == "T1"],
            "blocked": race.blocked_stats() if race is not None else {},
            "ctx": day_ctx.to_dict() if day_ctx is not None else {},
            "lifecycle": life_series[-1] if life_series else {},
            "lifecycle_series": life_series,
            "approximations": [
                "完整OHLCV最早在下一条缓存行情所属分钟结束后可见，最后一根无后续确认不参与回放",
                "vwap=3分钟(H+L+C)/3按量加权",
                "taker/bid 由 bar 推导（外盘占比/收盘位置）",
                "structure_clarity=近10根站上均价比例",
                "base_support=当日最低与均价×0.985 取高",
                "T+1：买入当日不卖出，止损最早次日生效",
            ],
        }
        hp_events = hot_pool.events_log if hot_pool is not None else []
        hp_alerts = hot_pool.alerts_log if hot_pool is not None else []
        hp_seats = {c: st.to_dict() for c, st in hot_pool.seats.items()} if hot_pool is not None else {}
        hp_candidates = {c: ca.to_dict() for c, ca in hot_pool.candidates.items()} if hot_pool is not None else {}
        meta["hot_pool_alerts"] = hp_alerts
        meta["hot_pool_enabled"] = hot_pool is not None
        meta["hot_pool_diagnostics"] = hot_pool.frame_diagnostics if hot_pool is not None else {}
        meta["hot_pool_history"] = copy.deepcopy(hot_pool.observation_history) if hot_pool is not None else {}
        meta["hot_pool_history_diagnostics"] = copy.deepcopy(hot_pool.history_diagnostics) if hot_pool is not None else {}
        meta["hot_pool_pulses"] = {k: p.to_dict() for k, p in hot_pool.sector_engine.pulses.items()} if hot_pool is not None else {}
        if hot_pool is not None:
            meta["hot_pool_validation"] = hot_pool_validation(
                hp_events, hp_seats, records, codes, clock, mat, valid_bars=new_bar)
        return ReplayResult(
            day=day, records=records, regime_series=regime_series,
            tier_stats=stats, meta=meta, orders=orders, trades=trades, trade_stats=trade_stats,
            entries=entries,
            launch_signals=launch_signals,
            hot_pool_events=hp_events,
            hot_pool_seats=hp_seats,
            hot_pool_candidates=hp_candidates,
        )

    def discover(
        self,
        day: str,
        top_k: int = 20,
        cutoff: str = "14:00",
        opportunity_pct: float = 5.0,
    ) -> Dict[str, Any]:
        """让系统自己在全市场里选票，再用事后走势打分（不给答案）。

        口径：
            - 系统自选 = 每只票"首次达到 L2+"的那一刻，按 RAR 取前 top_k，且时间 <= cutoff；
            - 机会集   = 当日 10:00 到收盘涨幅 >= opportunity_pct 的票（事后真相）；
            - 命中     = 系统自选里当日收盘相对买入价 >= 2% 的比例；
            - 召回     = 机会集中被系统选中的比例；
            - 提升     = 命中率 / 全市场基准命中率。
        """
        self.cfg.step = max(2, int(self.cfg.step))
        res = self.run(day, first_only=True)
        if res.meta.get("error"):
            return {"day": day, "error": res.meta["error"]}

        def _hm(s: str) -> int:
            try:
                h, m = s.split(":")
                return int(h) * 60 + int(m)
            except Exception:
                return 24 * 60

        cutoff_min = _hm(cutoff)

        # 每只票首次 L2+（真实可执行时点）
        first: Dict[str, Dict[str, Any]] = {}
        for r in sorted(res.records, key=lambda x: x["ts"]):
            if r["tier"] < 2 or r["code"] in first:
                continue
            first[r["code"]] = r

        eligible = {c: r for c, r in first.items() if _hm(r["time"]) <= cutoff_min}
        picks = sorted(eligible.values(), key=lambda r: r["rar"], reverse=True)[:top_k]
        picks_ign = sorted(eligible.values(), key=lambda r: r.get("ignition", 0), reverse=True)[:top_k]

        # 机会集：当日 10:00 到收盘的涨幅（与系统无关）
        aligned = self._align(self._universe(day), day)
        opportunity: Dict[str, float] = {}
        if aligned is not None:
            codes = aligned["codes"]
            close = aligned["mat"]["close"]
            clock = aligned["clock"]
            day_start, _ = day_bounds(day)
            t10 = int(np.searchsorted(clock, day_start + 10 * 3600))
            t10 = max(0, min(t10, close.shape[1] - 1))
            p10 = close[:, t10]
            last = close[:, -1]
            for i, c in enumerate(codes):
                if np.isfinite(p10[i]) and p10[i] > 0 and np.isfinite(last[i]):
                    opportunity[c] = (float(last[i]) / float(p10[i]) - 1.0) * 100.0

        opp_set = {c for c, v in opportunity.items() if v >= opportunity_pct}
        pick_codes = {r["code"] for r in picks}
        hit = [r for r in picks if float(r.get("close_ret") or 0.0) >= 2.0]
        base_rate = (
            sum(1 for v in opportunity.values() if v >= 2.0) / len(opportunity)
            if opportunity else 0.0
        )
        precision = len(hit) / len(picks) if picks else 0.0
        recall = len(pick_codes & opp_set) / len(opp_set) if opp_set else 0.0

        hit_ign = [r for r in picks_ign if float(r.get("close_ret") or 0.0) >= 2.0]
        prec_ign = len(hit_ign) / len(picks_ign) if picks_ign else 0.0
        rec_ign = (len({r["code"] for r in picks_ign} & opp_set) / len(opp_set)) if opp_set else 0.0

        return {
            "day": day,
            "cutoff": cutoff,
            "picks_ign": picks_ign,
            "precision_ign": round(prec_ign, 3),
            "recall_ign": round(rec_ign, 3),
            "lift_ign": round(prec_ign / base_rate, 2) if base_rate > 0 else 0.0,
            "opportunity_pct": opportunity_pct,
            "universe": len(opportunity),
            "opportunity_n": len(opp_set),
            "picks": picks,
            "pick_n": len(picks),
            "hit_n": len(hit),
            "precision": round(precision, 3),
            "recall": round(recall, 3),
            "base_rate": round(base_rate, 3),
            "lift": round(precision / base_rate, 2) if base_rate > 0 else 0.0,
            "avg_close_ret": round(float(np.mean([r.get("close_ret", 0) for r in picks])), 2) if picks else 0.0,
            "opportunity_sample": sorted(opp_set)[:10],
        }

    def run_day(
        self,
        day: str,
        progress: Optional[Any] = None,
        focus: Iterable[str] = (),
        carry_codes: Iterable[str] = (),
    ) -> ReplayResult:
        """按时间顺序回放；自适应档位只使用此前已见的横截面。"""
        result = self.run(day, progress=progress, focus=focus, carry_codes=carry_codes)
        result.meta["cuts_used"] = {"L{}".format(t): c for c, t in self.engine.cuts}
        return result


def _roll_mean(mat: np.ndarray, w: int) -> np.ndarray:
    """按行滚动均值（忽略 NaN），用于量比/振幅基准，避免循环里反复切片。"""
    out = np.empty_like(mat)
    for start in range(0, len(mat), 128):
        bars = mat[start:start + 128]
        result = out[start:start + 128]
        cs = np.nan_to_num(bars, nan=0.0)
        cc = np.isfinite(bars).astype("float64")
        np.cumsum(cs, axis=1, out=cs)
        np.cumsum(cc, axis=1, out=cc)
        result[:, :w] = cs[:, :w] / np.maximum(cc[:, :w], 1.0)
        if mat.shape[1] > w:
            result[:, w:] = (cs[:, w:] - cs[:, :-w]) / np.maximum(cc[:, w:] - cc[:, :-w], 1.0)
    return out


def intraday_vwap_slope_pct(vwaps, index: int) -> Optional[float]:
    """3 分钟回放以两根 bar（约 6 分钟）估算实时分时 VWAP 斜率。"""
    if index < 2:
        return None
    try:
        current, prior = float(vwaps[index]), float(vwaps[index - 2])
        if not (_isfinite(current) and _isfinite(prior)) or current <= 0 or prior <= 0:
            return None
        return (current / prior - 1.0) * 100.0
    except (IndexError, TypeError, ValueError, OverflowError):
        return None


def _forward_close_outcome(closes, bar_index: int, entry: float,
                           horizon: int = 20, target_pct: float = 2.0,
                           stop_pct: float = 1.0) -> Dict[str, Any]:
    """以后续收盘价标注 60 分钟跟随，不向信号决策暴露未来 bar。"""
    end = bar_index + 1 + horizon
    if entry <= 0 or end > len(closes):
        return {"known": False}
    window = np.asarray(closes[bar_index + 1:end], dtype="float64")
    if len(window) != horizon or not np.isfinite(window).all():
        return {"known": False}
    target = np.flatnonzero(window >= entry * (1.0 + target_pct / 100.0))
    stop = np.flatnonzero(window <= entry * (1.0 - stop_pct / 100.0))
    target_i = int(target[0]) if len(target) else None
    stop_i = int(stop[0]) if len(stop) else None
    return {
        "known": True,
        "follow_through": target_i is not None and (stop_i is None or target_i < stop_i),
        "target_bar": target_i + 1 if target_i is not None else None,
        "max_close_ret_pct": round((float(np.max(window)) / entry - 1.0) * 100.0, 2),
        "min_close_ret_pct": round((float(np.min(window)) / entry - 1.0) * 100.0, 2),
        "close_ret_pct": round((float(window[-1]) / entry - 1.0) * 100.0, 2),
    }


def _roll_max(mat: np.ndarray, w: int) -> np.ndarray:
    out = np.full_like(mat, -np.inf)
    for k in range(min(w, mat.shape[1])):
        out[:, k:] = np.fmax(out[:, k:], mat[:, : mat.shape[1] - k])
    out[~np.isfinite(out)] = np.nan
    return out


def _shift1(mat: np.ndarray) -> np.ndarray:
    out = np.full_like(mat, np.nan)
    if mat.shape[1] > 1:
        out[:, 1:] = mat[:, :-1]
    return out


def _future_extremes(close: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """每个 (code, t) 之后（严格 t+1 起）的最高/最低收盘价。

    用于计算 MFE/MAE 与"同一时刻全池基线"，后者是把"今天普涨"剥离出去，
    否则任何档位在上涨日都显得很准，无法判断梯度是否真的有区分度。
    """
    n_code, n_t = close.shape
    fut_max = np.full_like(close, np.nan)
    fut_min = np.full_like(close, np.nan)
    for i in range(n_code):
        rev = close[i][::-1]
        if n_t > 1:
            fut_max[i, :-1] = np.fmax.accumulate(rev[:-1])[::-1]
            fut_min[i, :-1] = np.fmin.accumulate(rev[:-1])[::-1]
        elif n_t:
            fut_max[i, 0] = fut_min[i, 0] = close[i, 0]
    return fut_max, fut_min


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def focus_summary(records: List[Dict[str, Any]], codes: Iterable[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for raw in codes:
        code = str(raw).strip().zfill(6)
        rows = sorted([r for r in records if r.get("code") == code], key=lambda r: r["ts"])
        if not rows:
            out.append({"code": code, "hit": False, "reason": "未捕捉：当日无 L1 以上决策"})
            continue
        act = [r for r in rows if r["tier"] >= 2]
        first = act[0] if act else rows[0]
        best = max(rows, key=lambda r: (r["tier"], r["rar"]))
        out.append(
            {
                "code": code,
                "hit": bool(act),
                "first_time": first["time"],
                "first_tier": first["tier"],
                "first_tier_name": first["tier_name"],
                "first_rar": first["rar"],
                "first_entry": first["entry"],
                "first_pct": first["pct"],
                "first_temp": first["temp"],
                "first_flip": first["flip"],
                "mfe": first["mfe"],
                "mae": first["mae"],
                "close_ret": first["close_ret"],
                "excess": first.get("excess", 0.0),
                "best_tier": best["tier"],
                "best_time": best["time"],
                "best_rar": best["rar"],
                "signals": len(rows),
            }
        )
    return out


def render_focus(result: ReplayResult, codes: Iterable[str]) -> str:
    rows = focus_summary(result.records, codes)
    if not rows:
        return ""
    diag = (result.meta or {}).get("focus_diag") or {}
    dist = (result.meta or {}).get("rar_dist") or {}
    lines = ["## 验收标的（走出来的答案 vs 系统触发）", ""]
    lines.append("| 代码 | 结论 | 首触发 | 级别 | RAR | 触发时涨幅 | 温度 | 之后MFE | MAE | 收盘 | 当日最高级 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        if not r.get("hit") and r.get("first_time") is None:
            lines.append("| {} | ❌ 未捕捉 | - | - | - | - | - | - | - | - | - |".format(r["code"]))
            continue
        verdict = "✅ 捕捉" if r["hit"] else "⚠️ 仅观察"
        lines.append(
            "| {} | {} | {} | {} | {} | {}% | {}℃ | {}% | {}% | {}% | L{} |".format(
                r["code"], verdict, r["first_time"], r["first_tier_name"], r["first_rar"],
                r["first_pct"], r["first_temp"], r["mfe"], r["mae"], r["close_ret"], r["best_tier"],
            )
        )
    lines.append("")

    if diag:
        lines.append("### 未达标原因诊断（当日该标的最高 RAR）")
        lines.append("| 代码 | 最高RAR | 时间 | 判定 | 否决原因 | 位置/承接/意愿/环境 |")
        lines.append("|---|---|---|---|---|---|")
        for code, d in diag.items():
            ax = d.get("axes") or {}
            lines.append(
                "| {} | {} | {} | {} | {} | {}/{}/{}/{} |".format(
                    code, d.get("max_rar"), d.get("time"), d.get("tier_name"),
                    d.get("veto") or "-",
                    ax.get("position"), ax.get("support"), ax.get("intent"), ax.get("regime"),
                )
            )
        lines.append("")
        if dist:
            lines.append(
                "当日全池 RAR 分布：p50={} / p90={} / p98={} / max={}　"
                "（对照可判断阈值是否偏高：若验收标的最高分落在 p90~p98 之间，说明只需下调到 p95 左右即可捕捉）".format(
                    dist.get("p50"), dist.get("p90"), dist.get("p98"), dist.get("max")
                )
            )
            lines.append("")
    return "\n".join(lines)


def render_discover(d: Dict[str, Any]) -> str:
    if d.get("error"):
        return "## 全市场自选\n\n- ❌ {}".format(d["error"])
    lines = ["## 全市场自选（系统自己挖，未给答案）", ""]
    lines.append(
        "- {}｜全池 {} 只｜当日涨幅≥{}% 的机会 {} 只｜系统自选 {} 只（{} 前）".format(
            d["day"], d["universe"], d["opportunity_pct"], d["opportunity_n"],
            d["pick_n"], d["cutoff"],
        )
    )
    lines.append(
        "- 按 RAR 自选：命中率 {:.1%}（收盘≥+2%）｜基准 {:.1%}｜提升 {}x｜**召回 {:.1%}**".format(
            d["precision"], d["base_rate"], d["lift"], d["recall"],
        )
    )
    lines.append(
        "- 按点火强度自选：命中率 {:.1%}｜提升 {}x｜**召回 {:.1%}**".format(
            d.get("precision_ign", 0.0), d.get("lift_ign", 0.0), d.get("recall_ign", 0.0),
        )
    )
    lines.append(
        "- 自选平均收盘收益 {}%｜机会集 {} 只（10:00→收盘 ≥{}%）".format(
            d["avg_close_ret"], d["opportunity_n"], d["opportunity_pct"],
        )
    )
    lines.append("")
    lines.append("| # | 代码 | 首次L2+ | 级别 | RAR | 点火 | 买入价 | 当时涨幅 | 之后MFE | 收盘 | 超额 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for i, r in enumerate(d["picks"], 1):
        lines.append(
            "| {} | {} | {} | {} | {} | {} | {} | {}% | {}% | {}% | {}% |".format(
                i, r["code"], r["time"], r["tier_name"], r["rar"], r.get("ignition", 0),
                r["entry"], r["pct"], r["mfe"], r["close_ret"], r.get("excess", 0),
            )
        )
    lines.append("")
    return "\n".join(lines)


def summarize_tiers(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按档位统计事后表现：MFE / MAE / 收盘收益 / 胜率。"""
    out: Dict[str, Any] = {}
    for tier in (4, 3, 2, 1):
        rows = [r for r in records if r.get("tier") == tier]
        if not rows:
            out["L{}".format(tier)] = {"n": 0}
            continue
        mfe = [float(r["mfe"]) for r in rows]
        mae = [float(r["mae"]) for r in rows]
        ret = [float(r["close_ret"]) for r in rows]
        exc = [float(r.get("excess", 0.0)) for r in rows]
        wins = sum(1 for x in mfe if x >= 1.5)
        beats = sum(1 for x in exc if x > 0)
        out["L{}".format(tier)] = {
            "n": len(rows),
            "codes": len({r["code"] for r in rows}),
            "mfe_avg": round(float(np.mean(mfe)), 2),
            "mfe_p90": round(float(np.percentile(mfe, 90)), 2),
            "mae_avg": round(float(np.mean(mae)), 2),
            "close_ret_avg": round(float(np.mean(ret)), 2),
            "excess_avg": round(float(np.mean(exc)), 2),
            "beat_rate": round(beats / len(rows), 3),
            "win_rate": round(wins / len(rows), 3),
            "avg_size_pct": round(float(np.mean([r["size_pct"] for r in rows])), 1),
        }
    return out


def render_report(result: ReplayResult, top: int = 20) -> str:
    m = result.meta
    lines = ["# 融合梯度回放报告 {}".format(result.day), ""]
    if m.get("error"):
        lines.append("- ❌ {}".format(m["error"]))
        return "\n".join(lines)

    lines.append(
        "- 标的 {} 只｜bar {} 根｜评估 {} 次｜记录 {} 条".format(
            m["codes"], m["bars"], m["evaluations"], m["records"]
        )
    )
    launch = m.get("launch_validation") or {}
    if launch:
        lines.append(
            "- A/B 主升回放：观察结构 {}｜确认形态 {}｜L2 人工确认 {}｜L3+ 人工确认 {}｜"
            "误报 {} / {}｜漏报 {} / {}（20 根收盘线口径）".format(
                launch.get("shape_watch_first", 0), launch.get("confirmed_shape_first", 0),
                launch.get("l2_alerts", 0), launch.get("l3_plus_alerts", 0),
                launch.get("false_positives", 0), launch.get("known_alerts", 0),
                launch.get("missed_opportunities", 0), launch.get("positive_opportunities", 0),
            )
        )
        if launch.get("missed_by_reason"):
            lines.append("- 漏报归因：{}".format(
                " / ".join("{}×{}".format(reason, count)
                           for reason, count in sorted(launch["missed_by_reason"].items(), key=lambda item: -item[1]))
            ))
        for item in sorted(result.launch_signals, key=lambda row: row.get("ts", 0))[:20]:
            outcome = item.get("outcome") or {}
            follow = (
                "未满60分钟" if not outcome.get("known") else
                "后续命中" if outcome.get("follow_through") else "后续未命中"
            )
            lines.append(
                "  - {} {} {} {} L{} {} 斜率{}%｜{}".format(
                    item.get("time", ""), item.get("code", ""), item.get("name", ""),
                    item.get("type", ""), item.get("tier", 0), item.get("permission", ""),
                    item.get("vwap_slope_5m_pct"), follow,
                )
            )
        lines.append("")
    if m.get("cuts_used"):
        lines.append(
            "- 自适应分档（当日分位 + 绝对下限）：{}".format(
                " / ".join("{}≥{}".format(k, v) for k, v in m["cuts_used"].items())
            )
        )
    lines.append("")

    if m.get("focus"):
        section = render_focus(result, m["focus"])
        if section:
            lines.append(section)

    # 信号面板：所有信号的统计（不是只列前几名）
    try:
        _panel = build_panel(records=result.records, entries=result.entries,
                             meta=result.meta, deploy_count=0)
        lines.append(render_panel(_panel))
    except Exception as exc:
        lines.append("（信号面板生成失败：{}）".format(exc))
        lines.append("")

    lines.append("## 分档事后表现（MFE=之后最高收盘，MAE=之后最低收盘，超额=相对同时刻全池）")
    lines.append("| 档位 | 样本 | 标的数 | 平均MFE | MFE p90 | 平均MAE | 收盘收益 | 超额 | 跑赢率 | 胜率(≥1.5%) | 平均仓位 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for tier in ("L4", "L3", "L2", "L1"):
        s = result.tier_stats.get(tier) or {}
        if not s.get("n"):
            lines.append("| {} | 0 | - | - | - | - | - | - | - | - | - |".format(tier))
            continue
        lines.append(
            "| {} | {} | {} | {} | {} | {} | {} | {} | {:.1%} | {:.1%} | {} |".format(
                tier, s["n"], s["codes"], s["mfe_avg"], s["mfe_p90"], s["mae_avg"],
                s["close_ret_avg"], s["excess_avg"], s["beat_rate"], s["win_rate"], s["avg_size_pct"],
            )
        )
    lines.append("")

    if result.orders:
        lines.append(render_trades(result.orders, result.trades))
        lines.append("")

    ents = result.entries or result.meta.get("entries_detail") or []
    if ents:
        lines.append(render_entries(ents, result.day, top=20))
        # 入局后表现
        _mfe = [float(e.get("mfe") or 0.0) for e in ents]
        _mae = [float(e.get("mae") or 0.0) for e in ents]
        _cr = [float(e.get("close_ret") or 0.0) for e in ents]
        _chase = [float(e.get("since_first_pct") or 0.0) for e in ents]
        lines.append(
            "- 入局 {} 笔｜平均自首异动涨幅 {:+.2f}%（第一波）｜之后MFE {:+.2f}%｜MAE {:+.2f}%｜收盘 {:+.2f}%".format(
                len(ents), float(np.mean(_chase)) if _chase else 0.0,
                float(np.mean(_mfe)) if _mfe else 0.0,
                float(np.mean(_mae)) if _mae else 0.0,
                float(np.mean(_cr)) if _cr else 0.0,
            )
        )
        lines.append("")

    _all_ev = result.meta.get("evictions") or []
    _ev = [e for e in _all_ev if e.get("post_entry")]
    if _all_ev:
        _pnl = [float(e.get("pnl_from_enter") or 0.0) for e in _ev]
        lines.append("## 入局后剔除（{} 笔）｜观察期过期 {} 笔".format(len(_ev), len(_all_ev) - len(_ev)))
        lines.append("")
        lines.append("| 代码 | 剔除 | 剔除价 | 原因 | 入局涨幅 | 入局→剔除 | 证据链 |")
        lines.append("|---|---|---|---|---|---|---|")
        for e in _ev[:15]:
            lines.append("| {} | {} | {} | {} | {:+.1f}% | {:+.2f}% | {} |".format(
                e["code"], e["time"], e["price"], e["reason"], e["enter_pct"],
                e["pnl_from_enter"], (e.get("chain") or "-")[:40]))
        lines.append("")
        lines.append("- 入局后剔除 {} 笔｜入局→剔除 平均 {:+.2f}%｜其中亏损 {} 笔".format(
            len(_ev), float(np.mean(_pnl)) if _pnl else 0.0, sum(1 for x in _pnl if x < 0)))
        lines.append("")

    lines.append("## 温度轨迹")
    lines.append("| 时间 | 温度 | 阶段 | 翻转 | 斜率 | 上涨占比 | 涨停 |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in result.regime_series:
        lines.append(
            "| {} | {} | {} | {} | {} | {} | {} |".format(
                r["time"], r["temp"], r["stage"], r["flip"], r["slope"], r["up_ratio"], r["limit_up"]
            )
        )
    lines.append("")

    lines.append("## 否决原因 Top")
    if m.get("veto_counts"):
        for k, v in m["veto_counts"].items():
            lines.append("- {}：{}".format(k, v))
    else:
        lines.append("- 无")
    lines.append("")

    lines.append("## 决策明细 Top {}".format(top))
    lines.append("| 时间 | 代码 | 级别 | RAR | 仓位 | 涨幅 | MFE | MAE | 收盘 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    ranked = sorted(result.records, key=lambda r: (r["tier"], r["rar"]), reverse=True)[:top]
    for r in ranked:
        lines.append(
            "| {} | {} | {} | {} | {}% | {}% | {}% | {}% | {}% |".format(
                r["time"], r["code"], r["tier_name"], r["rar"], r["size_pct"],
                r["pct"], r["mfe"], r["mae"], r.get("close_ret") if r.get("close_ret") is not None else "未知",
            )
        )
    lines.append("")
    lines.append("## 近似说明")
    for item in m.get("approximations", []):
        lines.append("- {}".format(item))
    return "\n".join(lines)


def save_result(result: ReplayResult, out_dir: Optional[str] = None) -> Dict[str, str]:
    out_dir = out_dir or os.path.join(_app_root(), "logs", "fusion_replay")
    os.makedirs(out_dir, exist_ok=True)
    jsonl_path = os.path.join(out_dir, "{}.jsonl".format(result.day))
    md_path = os.path.join(out_dir, "{}.md".format(result.day))
    with open(jsonl_path, "w", encoding="utf-8") as f:
        for r in result.records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(render_report(result))
    return {"jsonl": jsonl_path, "markdown": md_path}


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="融合梯度按日回放")
    parser.add_argument("--day", default="", help="交易日 YYYY-MM-DD，默认取缓存最后一天")
    parser.add_argument("--top", type=int, default=600, help="参与回放的标的数")
    parser.add_argument("--step", type=int, default=1, help="每 N 根 bar 评估一次")
    parser.add_argument("--cache", default="", help="分钟线缓存路径")
    parser.add_argument("--focus", default="", help="验收标的，逗号分隔，如 688787,300296")
    parser.add_argument("--fill", default="limit", choices=("limit", "market"), help="成交方式：挂限价等回踩 / 次根开盘市价")
    parser.add_argument("--max-pos", type=int, default=5, help="每日最多开仓数")
    parser.add_argument("--out", default="", help="输出目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    parser.add_argument("--discover", action="store_true", help="全市场自选模式：系统自己选票并打分")
    parser.add_argument("--top-k", type=int, default=20, help="自选前 K 只")
    parser.add_argument("--cutoff", default="14:00", help="自选时间上限 HH:MM")
    parser.add_argument("--state", default="", help="跟踪器状态文件（指定则跨日携带，收盘落盘）")
    parser.add_argument("--no-struct-floor", action="store_true",
                        help="关闭结构验证直通 L4 保底（A/B 对照实验用）")
    args = parser.parse_args(argv)

    focus = tuple(c.strip() for c in args.focus.split(",") if c.strip())
    rp = DayReplay(
        cache_path=args.cache or None,
        config=ReplayConfig(top_n=args.top, step=args.step, focus_codes=focus,
                            fill_mode=args.fill, max_positions_per_day=args.max_pos,
                            state_path=args.state,
                            struct_floor=not args.no_struct_floor),
    )
    if not rp.cache:
        print("❌ 找不到可用的分钟线缓存")
        return 2
    day = args.day or (rp.days()[-1] if rp.days() else today_str())

    if args.discover:
        disc = rp.discover(day, top_k=args.top_k, cutoff=args.cutoff)
        if args.json:
            print(json.dumps({k: v for k, v in disc.items() if k != "picks"}, ensure_ascii=False, indent=2))
        else:
            print(render_discover(disc))
        return 0

    result = rp.run_day(day, focus=focus)
    paths = save_result(result, args.out or None)

    if args.json:
        print(json.dumps({"day": day, "meta": result.meta, "tier_stats": result.tier_stats}, ensure_ascii=False, indent=2))
    else:
        print(render_report(result))
    print("\n落盘: {} | {}".format(paths["jsonl"], paths["markdown"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
