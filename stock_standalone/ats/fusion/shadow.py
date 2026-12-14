# -*- coding: utf-8 -*-
"""ats/fusion/shadow.py — 影子观察器（P1）。

职责边界（很重要）：
    - 只读。不改 decision、不改 snap、不下单、不发语音。
    - 仅写影子分片及跟踪状态，不回写 PAPER 或执行入口。
    - 任何异常都吞掉并计数，绝不影响主循环——融合层是"旁听者"。

为什么先做影子：
    现有 9 套打分与监理规则已经在实盘跑着，直接替换等于同时改风控与执行。
    先用 10 个交易日把两套结论并行记录下来，才能回答三个问题：
        1) 覆盖率：有多少标的能构造出有效事件（missing 字段多不多）；
        2) 分歧点：融合层说 L3+ 而现有逻辑否决的，事后谁对；
        3) 分级单调性：L4 的胜率是否真的高于 L3/L2/L1。
"""

from __future__ import annotations

import json
import hashlib
import logging
import math
import os
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from queue import SimpleQueue, Empty
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

from ats.fusion.adapter import LaunchTracker, build_event, in_trading_session, is_today, today_str


def _quantize_float_tree(val: Any, *, is_time_key: bool = False) -> Any:
    """对非时间戳浮点做 4 位小数紧凑量化，消除 18 字符 float64 尾数噪音。"""
    if isinstance(val, bool) or val is None:
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or is_time_key:
            return val
        return round(val, 4)
    if isinstance(val, dict):
        return {
            k: _quantize_float_tree(
                v,
                is_time_key=isinstance(k, str) and (k in ("ts", "time") or k.endswith(("_ts", "_time"))),
            )
            for k, v in val.items()
        }
    if isinstance(val, list):
        return [_quantize_float_tree(v, is_time_key=is_time_key) for v in val]
    return val


def _slim_event_snapshot(event_dict: Dict[str, Any]) -> Dict[str, Any]:
    """精简事件快照：剥离与顶层完全重复的 extra.observation_evidence 并量化浮点精度。"""
    if not isinstance(event_dict, dict):
        return event_dict
    slim = dict(event_dict)
    extra = slim.get("extra")
    if isinstance(extra, dict) and "observation_evidence" in extra:
        extra_copy = dict(extra)
        extra_copy.pop("observation_evidence", None)
        slim["extra"] = extra_copy
    return _quantize_float_tree(slim)
from ats.fusion.anomaly import PATTERN_BOX10_VWAP_HOVER, PATTERN_COUNTER_HOLD, PATTERN_COUNTER_RECLAIM, PATTERN_LATENT_BREAK, PATTERN_STRUCTURE_CONFIRM, PATTERN_OPEN_LOW_VWAP_SURGE, counter_reclaim, detect_patterns, pattern_score, rolling_vwaps
from ats.fusion.config import engine_params, load_config
from ats.fusion.launch_signal import classify_launch
from ats.fusion.engine import FusionBus, FusionEngine
from ats.fusion.kernel import (
    check_data_hygiene,
    compute_config_fingerprint,
    compute_tier_floor,
    resolve_prime_leader,
)
from ats.fusion.regime import MarketRegime, MarketRegimeTracker, RegimeSample
from ats.fusion.structure_timeline import (
    STATUS_BROKEN,
    STATUS_CONFIRMED,
    STATUS_EVICTED,
    STATUS_LABEL,
    STATUS_WAITING,
    StructureSnapshot,
    StructureTimeline,
)
from ats.fusion.tracker import RaceTracker
from ats.fusion.vanguard import (
    LABEL_FLAG,
    LABEL_FOLLOW,
    LABEL_PRIME,
    LABEL_STRIKE,
    LABEL_VANGUARD,
    SectorClock,
)

logger = logging.getLogger(__name__)

_BUY_ACTIONS = ("买入", "加仓", "BUY", "ADD")
_TRACKER_SOURCES = frozenset(("live_strategy", "counter_reclaim", "vanguard_funnel", "strategy_observation"))

_DEFAULT_CUT_FLOORS = {4: 68.0, 3: 60.0, 2: 52.0, 1: 45.0}
_CUT_QUANTILES = ((4, 98.0), (3, 92.0), (2, 80.0), (1, 60.0))


def _quantile(sorted_vals: List[float], q: float) -> float:
    """纯 Python 线性插值分位（避免为一行统计引入 numpy 依赖）。"""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = (q / 100.0) * (n - 1)
    lo = int(pos)
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def adaptive_cuts(samples: List[float], floors: Optional[Dict[int, float]] = None) -> tuple:
    """按当日 RAR 分布取分位阈值，并受绝对下限约束，保证 4>3>2>1 严格递减。"""
    floors = floors or _DEFAULT_CUT_FLOORS
    vals = sorted(float(x) for x in samples)
    out: List[tuple] = []
    prev = 101.0
    for tier, q in _CUT_QUANTILES:
        cut = max(float(floors.get(tier, 0.0)), _quantile(vals, q))
        cut = round(cut, 1)
        cut = min(cut, round(prev - 0.1, 1))
        out.append((cut, tier))
        prev = cut
    return tuple(out)


def _pick_float(*values: Any, default: float = 0.0) -> float:
    for v in values:
        if v is None or v == "":
            continue
        try:
            return float(v)
        except Exception:
            continue
    return default


def _app_root() -> str:
    from sys_utils import get_app_root
    return get_app_root()


class FusionShadow:
    """影子观察器。线程安全，失败静默。"""
    _ACTIVE_INSTANCE: Optional["FusionShadow"] = None

    @classmethod
    def get_active_instance(cls) -> Optional["FusionShadow"]:
        return cls._ACTIVE_INSTANCE

    @staticmethod
    def _tracks_source(source: str) -> bool:
        return source in _TRACKER_SOURCES

    def _record_launch_vwap_slope(self, code: str, ts: float, vwap: float) -> Optional[float]:
        """用同一标的已到达的真实分时 VWAP 样本计算约 5 分钟斜率。"""
        if not (0.0 < ts < float("inf") and 0.0 < vwap < float("inf")):
            return None
        with self._launch_vwap_lock:
            samples = self._launch_vwap_samples.setdefault(str(code).zfill(6), [])
            if samples and ts < samples[-1][0]:
                samples.clear()
            if samples and ts - samples[-1][0] < 30.0:
                samples[-1] = (ts, vwap)
            else:
                samples.append((ts, vwap))
            cutoff = ts - 600.0
            while samples and samples[0][0] < cutoff:
                samples.pop(0)
            prior = [item for item in samples[:-1] if 240.0 <= ts - item[0] <= 420.0]
            if not prior:
                return None
            _, baseline = min(prior, key=lambda item: abs((ts - item[0]) - 300.0))
            if baseline <= 0:
                return None
            return (vwap / baseline - 1.0) * 100.0

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        regime_provider: Optional[Callable[[float], Optional[MarketRegime]]] = None,
        root: Optional[str] = None,
    ):
        self.cfg = config or load_config()
        self.enabled = bool(self.cfg.get("enabled", True))
        self.shadow_only = bool(self.cfg.get("shadow_only", True))

        params = engine_params(self.cfg)
        self.engine = FusionEngine(params=params)
        pf = self.cfg.get("portfolio") or {}
        self.bus = FusionBus(
            self.engine,
            max_l4=int(pf.get("max_l4", 2)),
            max_total_pct=float(pf.get("max_total_pct", 85.0)),
        )
        self.launch = LaunchTracker()
        self.regime_tracker = MarketRegimeTracker()
        self.tracker = RaceTracker()
        self._tracker_loaded = False
        self._strategy_observation_days = {}
        self._tracker_dirty = False
        self._last_tracker_save = 0.0
        self._tracker_save_interval = max(1.0, float(self.cfg.get("tracker_save_interval_s", 60.0)))
        self._tracker_post_close_saved_day = ""
        self.sector_clock = SectorClock()
        self._prime_leader_by_sector: Dict[str, str] = {}
        self._latent_pool: Dict[str, float] = {}
        self._counter_reclaim_first: Dict[str, float] = {}
        self._launch_vwap_samples: Dict[str, List[tuple]] = {}
        self._launch_vwap_lock = threading.Lock()
        self._regime_provider = regime_provider

        # 结构机会时间轴
        self._struct_timeline = StructureTimeline(
            cushion_min=float(self.cfg.get("struct_cushion_min", 0.20) or 0.20),
            max_break_n=int(self.cfg.get("struct_max_break_n", 3) or 3),
            rearm_bars=int(self.cfg.get("struct_rearm_bars", 3) or 3),
            drawdown_limit=float(self.cfg.get("struct_drawdown_limit", 1.5) or 1.5),
        )

        self._lock = threading.Lock()
        self._regime_lock = threading.Lock()
        self._market_sample: Optional[Dict[str, float]] = None
        self._stats: Dict[str, Any] = {
            "records": 0,
            "errors": 0,
            "skipped_interval": 0,
            "tier_counts": {0: 0, 1: 0, 2: 0, 3: 0, 4: 0},
            "divergence": {"both_buy": 0, "fusion_only": 0, "legacy_only": 0, "both_skip": 0},
            "missing": {},
        }

        self._root = root or _app_root()
        self._log_dir = os.path.join(self._root, self.cfg.get("log_dir", "logs/fusion_shadow"))
        self._tracker_state_path = os.path.join(
            self._log_dir, "tracker_state_live_strategy_{}.json".format(os.getpid())
        )
        self._max_per_day = int(self.cfg.get("max_records_per_day", 200000))
        self._sample_interval = float(self.cfg.get("sample_interval_s", 3.0))
        self._session_gate = bool(self.cfg.get("session_gate", True))
        self._last_sample: Dict[str, float] = {}

        self._observation_state: Dict[str, tuple] = {}
        self._observation_last_ts: Dict[str, float] = {}
        self._observation_active: Dict[str, bool] = {}
        self._observation_high_tier: Dict[str, bool] = {}
        self._observation_last_probe: Dict[str, tuple] = {}
        self._observation_heartbeat = max(60.0, float(self.cfg.get("observation_state_heartbeat_s", 600.0) or 600.0))
        self._observation_low_tier_heartbeat = max(
            self._observation_heartbeat,
            float(self.cfg.get("observation_low_tier_heartbeat_s", 3600.0) or 3600.0),
        )
        self._observation_recheck_interval = max(
            10.0, float(self.cfg.get("observation_recheck_interval_s", 300.0) or 300.0)
        )
        self._tracker_save_lock = threading.Lock()
        self._tracker_save_seq = 0
        self._last_flushed_tracker_seq = 0

        self._fh = None
        self._fh_day = ""
        self._written_today = 0
        self._buf: List[str] = []
        self._last_flush = 0.0

        self._regime: Optional[MarketRegime] = None
        self._regime_ts = 0.0
        self._day = ""
        self._last_rebalance = 0.0

        # ---- 序列化与审计增强（P0/P1）----
        self._seq_no = 0
        self._session_id = "{}_{}_{}".format(today_str(), os.getpid(), int(time.time() * 1000))
        self._config_fingerprint = compute_config_fingerprint(self.cfg)
        self._dropped_write_count = 0
        self._max_records_truncated = False

        self._cuts_mode = str(self.cfg.get("tier_cuts_mode", "adaptive") or "adaptive").lower()
        self._cuts_min_samples = int(self.cfg.get("tier_cuts_min_samples", 30) or 30)
        self._cuts_floors = dict(_DEFAULT_CUT_FLOORS)
        cfg_floors = self.cfg.get("tier_cuts_floors")
        if isinstance(cfg_floors, dict):
            try:
                self._cuts_floors.update({int(k): float(v) for k, v in cfg_floors.items()})
            except Exception:
                pass
        self._rar_samples: List[float] = []
        self._latest_rar_by_code: Dict[str, float] = {}
        self.last_veto_by_code: Dict[str, Tuple[float, str]] = {}
        self._cuts: Optional[tuple] = None
        self._last_cut_n = 0

        # 梯度热榜持续跟踪独立观察状态机 (Step 3 生产采用已校准定稿配置)
        from ats.fusion.hot_pool import HotPoolState, HotPoolCalibratedConfig
        self.hot_pool = HotPoolState(config=HotPoolCalibratedConfig())
        self._last_hot_pool_save_ts = 0.0
        self._hot_pool_save_interval = max(1.0, float(self.cfg.get("hot_pool_save_interval_s", 60.0)))
        self._hot_pool_post_close_saved_day = ""
        self._hot_pool_seeded_day = ""
        self._hot_pool_signal_queue = SimpleQueue()
        self._hot_pool_step_lock = threading.Lock()
        self._hot_pool_observer_guard = threading.Lock()
        self._hot_pool_observer_stop = threading.Event()
        self._daily_open_low_lock = threading.Lock()
        self._daily_open_low_in_flight: Set[str] = set()
        self._daily_open_low_completed_day: str = ""
        self._daily_open_low_state: Tuple[str, Dict[str, Dict[str, Any]]] = ("", {})
        self._daily_open_low_perf: Dict[str, float] = {}
        self._daily_open_low_fingerprint = None
        self.alert_callback: Optional[Callable[[str, str, str], None]] = None
        FusionShadow._ACTIVE_INSTANCE = self

        if self.enabled:
            try:
                os.makedirs(self._log_dir, exist_ok=True)
                from ats.fusion.shadow_archive import register_archive_worker
                register_archive_worker(self._log_dir)
            except Exception as exc:
                logger.warning("[fusion] 影子日志目录创建失败，降级为仅内存: %s", exc)

    def set_alert_callback(self, cb: Optional[Callable[[str, str, str], None]]) -> None:
        """设置全局/系统级报警回调函数 (直连主系统 instock_MonitorTK._safe_on_voice_alert)"""
        self.alert_callback = cb
        if hasattr(self, "hot_pool") and self.hot_pool is not None:
            self.hot_pool.alert_callback = cb

    def write_checkpoint(self, kind: str = "STATE_CHECKPOINT") -> Optional[Dict[str, Any]]:
        """写入检查点记录（STATE_CHECKPOINT 或 EOF_CHECKPOINT）。"""
        if not self.enabled:
            return None
        now = time.time()
        day = today_str(now)
        with self._lock:
            self._seq_no += 1
            seq = self._seq_no
            rec = {
                "schema": 2,
                "checkpoint_kind": str(kind),
                "seq_no": seq,
                "session_id": self._session_id,
                "writer_pid": os.getpid(),
                "writer_exe": os.path.basename(sys.executable or ""),
                "ts": round(now, 3),
                "day": day,
                "config_fingerprint": self._config_fingerprint,
                "stats": dict(self._stats),
                "dropped_write_count": self._dropped_write_count,
                "max_records_truncated": self._max_records_truncated,
                "struct_states": self._struct_timeline.snapshot_state(),
            }
        self._append(rec, day)
        self.flush()
        return rec

    def _refresh_cuts(self) -> None:
        """当日样本足够时，用横截面分位重算 L0~L4 阈值；样本不足则沿用引擎固定阈值。"""
        if self._cuts_mode != "adaptive":
            return
        if len(self._latest_rar_by_code) >= self._cuts_min_samples:
            pool = list(self._latest_rar_by_code.values())
        else:
            pool = self._rar_samples
        n = len(pool)
        if n < self._cuts_min_samples:
            return
        total_n = len(self._rar_samples)
        if self._cuts is not None and (total_n - self._last_cut_n) < 20:
            return
        try:
            self._cuts = adaptive_cuts(pool, self._cuts_floors)
            self._last_cut_n = total_n
        except Exception as exc:
            logger.debug("[fusion] adaptive cuts failed: %s", exc)

    def current_cuts(self) -> tuple:
        return tuple(self._cuts) if self._cuts else tuple(self.engine.cuts)

    def update_market_breadth(
        self,
        up_ratio: float,
        limit_up: int = 0,
        limit_down: int = 0,
        seal_rate: float = 0.8,
        now: Optional[float] = None,
    ) -> None:
        ts = float(now if now is not None else time.time())
        with self._regime_lock:
            self._market_sample = {
                "ts": ts,
                "up_ratio": max(0.0, min(1.0, float(up_ratio))),
                "limit_up": int(limit_up),
                "limit_down": int(limit_down),
                "seal_rate": max(0.0, min(1.0, float(seal_rate))),
            }

    def _read_state_temp(self) -> float:
        state_map = self.cfg.get("state_temp_map") or {}
        try:
            import market_pulse_db  # type: ignore

            published = market_pulse_db.get_current_sentiment_state(today_str())
            if isinstance(published, dict):
                state = str(published.get("state") or "")
                if state in state_map:
                    return float(state_map[state])
        except Exception:
            pass
        return float(state_map.get("NEUTRAL", 50.0))

    def current_regime(self, now: Optional[float] = None) -> MarketRegime:
        now = float(now if now is not None else time.time())
        cached = self._regime
        if cached is not None and now - self._regime_ts < 60.0:
            return cached

        with self._regime_lock:
            if self._regime is not None and now - self._regime_ts < 60.0:
                return self._regime

            if self._regime_provider is not None:
                try:
                    provided = self._regime_provider(now)
                    if provided is not None:
                        self._regime = provided
                        self._regime_ts = now
                        return provided
                except Exception:
                    pass

            temp = self._read_state_temp()
            ms = self._market_sample
            if ms is not None and (now - float(ms.get("ts") or 0.0)) < 180.0:
                up_r = float(ms.get("up_ratio", temp / 100.0))
                lu = int(ms.get("limit_up", 0))
                ld = int(ms.get("limit_down", 0))
                sr = float(ms.get("seal_rate", 0.8))
                eff_temp = 0.55 * temp + 0.45 * (up_r * 100.0)
                sample = RegimeSample(
                    ts=now,
                    temp=eff_temp,
                    up_ratio=up_r,
                    limit_up=lu,
                    limit_down=ld,
                    seal_rate=sr,
                )
            else:
                sample = RegimeSample(ts=now, temp=temp, up_ratio=temp / 100.0, seal_rate=0.8)
            self._regime = self.regime_tracker.update(sample)
            self._regime_ts = now
            return self._regime

    def observe(
        self,
        code: str,
        row: Any,
        snap: Any = None,
        decision: Optional[Dict[str, Any]] = None,
        vetoed: bool = False,
        veto_reason: str = "",
        name: str = "",
        now: Optional[float] = None,
        source: str = "live_strategy",
        force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """记录一条影子决策。返回落盘记录（未落盘返回 None）。永不抛异常。"""
        if not self.enabled:
            return None
        now = float(now if now is not None else time.time())
        code = str(code or "")

        try:
            if not force and self._session_gate and is_today(now) and not in_trading_session(now):
                with self._lock:
                    self._stats["skipped_off_session"] = self._stats.get("skipped_off_session", 0) + 1
                return None

            day = today_str(now)
            with self._lock:
                if day != self._day:
                    prev_day = self._day
                    self._day = day
                    if prev_day:
                        self.launch.reset()
                        self.sector_clock = SectorClock()
                        self._prime_leader_by_sector.clear()
                        self._latent_pool.clear()
                        self._counter_reclaim_first.clear()
                        self._struct_timeline.reset(day)
                        self._last_sample.clear()
                        self._observation_state.clear()
                        self._observation_last_ts.clear()
                        self._observation_active.clear()
                        self._observation_high_tier.clear()
                        self._observation_last_probe.clear()
                        self._prune_observation_days_locked(day)
                        self._rar_samples.clear()
                        self._latest_rar_by_code.clear()
                        self._cuts = None
                        self._last_cut_n = 0

                last = self._last_sample.get(code, 0.0)
                if now - last < self._sample_interval:
                    self._stats["skipped_interval"] += 1
                    return None
                self._last_sample[code] = now

            if self._tracks_source(source) and not self._tracker_loaded:
                with self._lock:
                    if not self._tracker_loaded:
                        try:
                            self._load_tracker_states(day)
                        except Exception as exc:
                            logger.warning("[fusion] 跟踪状态恢复失败: %s", exc)
                        self._tracker_loaded = True

            price = 0.0
            try:
                price = float(row.get("trade") or row.get("price") or 0.0)
            except Exception:
                price = 0.0
            pct = 0.0
            try:
                pct = float(row.get("percent") or row.get("change_pct") or 0.0)
            except Exception:
                pct = 0.0
            vwap = 0.0
            try:
                vwap = float(row.get("vwap") or (snap or {}).get("vwap") or 0.0)
            except Exception:
                vwap = 0.0
            day_open = 0.0
            try:
                day_open = float(row.get("open") or (snap or {}).get("open") or price or 0.0)
            except Exception:
                day_open = price

            reset_wave = False
            try:
                reset_wave = bool((snap or {}).get("latent_break") or row.get("latent_break"))
            except Exception:
                reset_wave = False

            event = build_event(
                row=row,
                snap=snap,
                code=code,
                source=source,
                now=now,
                launch_ts=0.0,
                trade_date=day,
            )
            pct = event.pct

            # ---- 前置数据卫生门禁（严格防止脏数据污染状态机）----
            is_hygiene_ok, hygiene_reason = check_data_hygiene(
                event=event,
                expected_day=day,
                stale_seconds=float(self.engine.veto_params.get("stale_seconds", 20.0)),
            )

            patterns: List[str] = []
            launch_signal: Dict[str, Any] = {}
            lead_label = ""
            lead_score = 0.0
            sector = ""
            _is_prime = False
            _floor: Optional[int] = None
            _v3, _v5 = 0.0, 0.0
            track_dict: Dict[str, Any] = {}

            if not is_hygiene_ok:
                # 卫生门禁未通过：直接由引擎产出否决结论，坚决跳过所有状态机更新
                _tl = self._struct_timeline.get(code) or StructureSnapshot(code=code, status=STATUS_WAITING, ts=now)
                event.extra["struct_status"] = _tl.status
                regime = self.current_regime(now)
                with self._lock:
                    self._refresh_cuts()
                    active_cuts = self.current_cuts()
                fusion = self.engine.evaluate(event, regime, now=now, cuts=active_cuts)
            else:
                launch_ts = self.launch.note(code, now, pct, event.price, event.vwap, reset_wave=reset_wave)
                event.launch_ts = launch_ts
                price, vwap = event.price, event.vwap

                mkt_ret5 = float(event.extra.get("mkt_ret5") or 0.0)
                prev_pct = 0.0
                ret_std20 = 0.0
                try:
                    prev_pct = float(
                        event.extra.get("prev_pct")
                        or (snap or {}).get("prev_pct")
                        or (row.get("prev_pct") if hasattr(row, "get") else None)
                        or (row.get("per1d") if hasattr(row, "get") else None)
                        or 0.0
                    )
                    ret_std20 = float(row.get("ret_std20") or (snap or {}).get("ret_std20") or 0.0)
                except Exception:
                    prev_pct = 0.0
                    ret_std20 = 0.0

                _is_box10_ready = bool(
                    event.extra.get("is_box10_ready")
                    or (snap or {}).get("is_box10_ready")
                    or (row.get("is_box10_ready") if hasattr(row, "get") else False)
                )
                _hi_10d = float(
                    event.extra.get("hi_10d")
                    or (snap or {}).get("hi_10d")
                    or (row.get("hi_10d") if hasattr(row, "get") else 0.0)
                    or 0.0
                )
                _hi_pre1 = float(
                    event.extra.get("hi_pre1")
                    or (snap or {}).get("hi_pre1")
                    or (row.get("hi_pre1") if hasattr(row, "get") else 0.0)
                    or 0.0
                )
                _min_cushion = float(
                    event.extra.get("min_vwap_cushion")
                    or (snap or {}).get("min_vwap_cushion")
                    or (row.get("min_vwap_cushion") if hasattr(row, "get") else 0.0)
                    or 0.0
                )
                _is_struct_ready = bool(
                    event.extra.get("is_structure_prejudged")
                    or (snap or {}).get("is_structure_prejudged")
                    or (row.get("is_structure_prejudged") if hasattr(row, "get") else False)
                )
                _close_over_v10 = bool(
                    event.extra.get("close_over_vwap10")
                    or (snap or {}).get("close_over_vwap10")
                    or (row.get("close_over_vwap10") if hasattr(row, "get") else False)
                )
                _touch_cnt = int(
                    event.extra.get("vwap10_touch_count")
                    or (snap or {}).get("vwap10_touch_count")
                    or (row.get("vwap10_touch_count") if hasattr(row, "get") else 0)
                    or 0
                )
                _cushion_roll = _pick_float(
                    event.extra.get("cushion_roll"),
                    (snap or {}).get("cushion_roll"),
                    (row.get("cushion_roll") if hasattr(row, "get") else None),
                    default=_min_cushion,
                )
                _cushion_now = _pick_float(
                    event.extra.get("cushion_now"),
                    (snap or {}).get("cushion_now"),
                    (row.get("cushion_now") if hasattr(row, "get") else None),
                    default=0.0,
                )
                _close_pre1 = _pick_float(
                    event.extra.get("close_pre1"),
                    (snap or {}).get("close_pre1"),
                    (row.get("close_pre1") if hasattr(row, "get") else None),
                    default=0.0,
                )
                _prejudged = bool(_is_struct_ready)

                with self._lock:
                    _tl = self._struct_timeline.update(
                        code=code,
                        ts=now,
                        price=event.price,
                        vwap=event.vwap,
                        hi_pre1=_hi_pre1,
                        close_pre1=_close_pre1,
                        cushion_roll=_cushion_roll,
                        cushion_now=_cushion_now,
                        prejudged=_prejudged,
                    )
                event.extra["struct_status"] = _tl.status
                event.extra["struct_confirm_n"] = _tl.confirm_n
                event.extra["struct_break_n"] = _tl.break_n
                event.extra["struct_reason"] = _tl.reason
                event.extra["struct_cushion_roll"] = _tl.cushion_roll
                event.extra["struct_drawdown_pct"] = _tl.drawdown_pct

                patterns = list(
                    detect_patterns(
                        price=event.price,
                        day_open=day_open,
                        ma5=event.ma5,
                        ma10=event.ma10,
                        ma20=event.ma20,
                        pct=event.pct,
                        ret_std20=ret_std20,
                        vol_ratio=event.vol_ratio,
                        rs5=event.rs5,
                        mkt_ret5=mkt_ret5,
                        is_leader=event.is_leader,
                        vwap10=event.vwap_10d,
                        prev_pct=prev_pct,
                        is_box10_ready=_is_box10_ready,
                        hi_10d=_hi_10d,
                        hi_pre1=_hi_pre1,
                        min_vwap_cushion=_min_cushion,
                        is_structure_prejudged=_is_struct_ready,
                        close_over_vwap10=_close_over_v10,
                        vwap10_touch_count=_touch_cnt,
                        cushion_roll=_cushion_roll,
                        struct_status=_tl.status,
                        vol_dry=float(event.extra.get("vol_dry") or (snap or {}).get("vol_dry") or 1.0),
                    )
                )
                if reset_wave and PATTERN_LATENT_BREAK not in patterns:
                    patterns.append(PATTERN_LATENT_BREAK)

                _amount = _pick_float(row.get("amount"), (snap or {}).get("amount"))
                _volume = _pick_float(row.get("volume"), row.get("vol"), (snap or {}).get("volume"))
                _valid_amount = (event.vwap > 0 and _amount > 0 and _volume > 0 and
                                 any(0.95 <= _amount / (_volume * factor * event.vwap) <= 1.05 for factor in (1, 100)))
                _v3, _v5 = rolling_vwaps(event.extra, event.vwap, _amount / event.vwap if _valid_amount else 0)
                if event.extra.get("vwap_observed_days", 0) >= 5 and counter_reclaim(event.price, event.vwap, _v3,
                                   _v5, _close_pre1, event.pct,
                                   event.extra.get("market_pct"), event.sector_resonance,
                                   _pick_float(row.get("ratio"), row.get("vol_ratio"), (snap or {}).get("vol_ratio")),
                                   event.velocity_pct, float(event.extra.get("vwap_hold_ratio") or 0), event.extra.get("sector_pct")):
                    patterns.append(PATTERN_COUNTER_RECLAIM)
                    with self._lock:
                        self._counter_reclaim_first.setdefault(code, now)
                elif (code in self._counter_reclaim_first and event.velocity_pct >= -0.3
                      and float(event.extra.get("vwap_hold_ratio") or 0) >= 0.7
                      and counter_reclaim(event.price, event.vwap, _v3, _v5, _close_pre1, event.pct,
                                          event.extra.get("market_pct"), event.sector_resonance,
                                          _pick_float(row.get("ratio"), row.get("vol_ratio"), (snap or {}).get("vol_ratio")),
                                          0.001, float(event.extra.get("vwap_hold_ratio") or 0), event.extra.get("sector_pct"))):
                    patterns.append(PATTERN_COUNTER_HOLD)

                with self._lock:
                    if mkt_ret5 < -0.3 and event.rs5 >= 1.0 and event.pct < 3.0:
                        self._latent_pool.setdefault(code, now)
                    _lt = self._latent_pool.get(code)
                    if (
                        _lt is not None
                        and event.vwap_10d > 0
                        and event.price > event.vwap_10d
                        and 0.0 <= (now - _lt) <= 3600.0
                    ):
                        if PATTERN_LATENT_BREAK not in patterns:
                            patterns.append(PATTERN_LATENT_BREAK)

                if PATTERN_LATENT_BREAK in patterns and event.launch_ts > 0 and (now - event.launch_ts) > 600.0:
                    new_launch = self.launch.reset_code(code, max(0.0, now - 300.0))
                    event.launch_ts = new_launch

                online_patterns = [p for p in patterns if p != PATTERN_OPEN_LOW_VWAP_SURGE]
                event.extra["patterns"] = list(online_patterns)

                raw_sector = str(
                    event.extra.get("sector")
                    or (row.get("category") if hasattr(row, "get") else "")
                    or ""
                )
                sector = raw_sector.split(";")[0].strip() if raw_sector else ""
                prev_strong = bool(
                    event.extra.get("prev_strong_vwap")
                    or (snap or {}).get("prev_strong_vwap")
                    or (row.get("prev_strong_vwap") if hasattr(row, "get") else False)
                )
                today_strong = bool(event.pct > 0 and event.price >= event.vwap * 0.998)

                if sector and "lead_score" not in event.extra:
                    with self._lock:
                        _lead = self.sector_clock.observe(
                            code=code,
                            sector=sector,
                            ts=now,
                            pct=event.pct,
                            breakout=bool(online_patterns),
                            is_prime_leader=False,
                        )
                    ld_dict = _lead.to_dict()
                    ld_dict["lead_label"] = _lead.label
                    event.extra.update(ld_dict)

                raw_lead_label = str(event.extra.get("lead_label") or event.extra.get("label") or "")
                lead_gap_min = float(event.extra.get("lead_gap_min") or 0.0)

                _is_prime, lead_label = resolve_prime_leader(
                    code=code,
                    sector=sector,
                    prev_strong=prev_strong,
                    today_strong=today_strong,
                    raw_lead_label=raw_lead_label,
                    lead_gap_min=lead_gap_min,
                    prime_leader_by_sector=self._prime_leader_by_sector,
                    lock=self._lock,
                )
                event.extra["is_prime_leader"] = _is_prime
                event.extra["lead_label"] = lead_label

                lead_score = float(event.extra.get("lead_score") or 0.0)
                event.extra["vwap_slope_5m_pct"] = self._record_launch_vwap_slope(
                    code, float(event.ts), float(event.vwap)
                )
                _prior_low = _pick_float(
                    row.get("lastl1d"), (snap or {}).get("lastl1d"),
                    row.get("prev_low"), (snap or {}).get("prev_low"),
                )
                launch_signal = classify_launch(
                    event, day_open=day_open, prev_low=_prior_low,
                    prev_high=_hi_pre1, prejudged=_is_struct_ready,
                    struct_status=_tl.status,
                )
                event.extra["launch_signal"] = launch_signal
                _ps = pattern_score(online_patterns)
                if PATTERN_STRUCTURE_CONFIRM in patterns:
                    event.extra["structure_confirmed"] = True
                _floor = compute_tier_floor(
                    patterns=online_patterns,
                    struct_status=_tl.status,
                    is_prime=_is_prime,
                    is_leader=event.is_leader,
                    lead_label=lead_label,
                    ps=_ps,
                    struct_floor_enabled=True,
                    pattern_floor_enabled=True,
                    max_struct_floor_tier=getattr(self.engine, "max_struct_floor_tier", 4),
                )

                regime = self.current_regime(now)
                with self._lock:
                    self._refresh_cuts()
                    active_cuts = self.current_cuts()

                fusion = self.engine.evaluate(
                    event, regime, now=now, cuts=active_cuts, tier_floor=_floor
                )
                if online_patterns:
                    for p in online_patterns:
                        tag = "形态:{}".format(p)
                        if tag not in fusion.evidence:
                            fusion.evidence.append(tag)
                if launch_signal:
                    if (launch_signal["status"] == "CONFIRMED" and fusion.tier >= 2
                            and not fusion.veto_reason and not vetoed
                            and not fusion.provisional and fusion.coverage >= 0.70):
                        launch_signal["permission"] = "MANUAL_CONFIRM"
                    else:
                        launch_signal["permission"] = "WATCH"
                        if fusion.veto_reason:
                            launch_signal["reason"] += "；梯度否决:{}".format(fusion.veto_reason)
                        elif vetoed:
                            launch_signal["reason"] += "；既有策略否决"
                        elif launch_signal["status"] == "CONFIRMED":
                            launch_signal["reason"] += "；待L2及数据覆盖门禁确认"
                    if launch_signal["permission"] == "MANUAL_CONFIRM":
                        try:
                            from ats.reentry_tracker import get_reentry_tracker
                            prior_exit = get_reentry_tracker().prior_exit_context(code)
                            if prior_exit:
                                launch_signal["reentry_permission"] = "MANUAL_CONFIRM"
                                launch_signal["prior_exit"] = prior_exit
                        except Exception as exc:
                            logger.debug("[fusion] 历史平仓上下文不可用 %s: %s", code, exc)
                    fusion.evidence.append(
                        "早盘启动:{}；{}；许可:{}".format(
                            launch_signal["label"], launch_signal["reason"], launch_signal["permission"]
                        )
                    )
                    if launch_signal.get("reentry_permission"):
                        fusion.evidence.append("重新介入许可：存在历史平仓，当前独立入场信号成立；持仓未核实")
                if lead_label in (LABEL_VANGUARD, LABEL_FLAG):
                    ltag = "先锋:{}({:.0f})".format(lead_label, lead_score)
                    if ltag not in fusion.evidence:
                        fusion.evidence.append(ltag)

            # 更新组合 Bus（直接复用当次 fusion，消除二次无参重评）
            prepared_tracker = None
            with self._lock:
                self._rar_samples.append(float(fusion.rar))
                if len(self._rar_samples) > 4000:
                    del self._rar_samples[:1000]
                if code:
                    self._latest_rar_by_code[code] = float(fusion.rar)
                    if len(self.last_veto_by_code) > 6000:
                        self.last_veto_by_code.clear()
                    self.last_veto_by_code[code] = (now, str(fusion.veto_reason or ""))
                self.bus.update(event, regime, decision=fusion, cuts=active_cuts, tier_floor=_floor)
                if now - self._last_rebalance >= 60.0:
                    try:
                        self.bus.rebalance()
                        self._last_rebalance = now
                    except Exception:
                        pass
                try:
                    if (is_hygiene_ok
                            and self._tracks_source(source)
                            and "pct" not in event.extra.get("missing", ())
                            and event.trade_date == day):
                        _st = self.tracker.update(
                            code=code, ts=now, price=event.price, pct=event.pct,
                            vwap10=event.vwap_10d, vwap=event.vwap, vol_ratio=event.vol_ratio,
                            tier=fusion.tier, rar=fusion.rar, patterns=online_patterns, day=day,
                            anomaly=bool(online_patterns) or fusion.tier >= 2,
                            consensus=float(event.extra.get("consensus") or 0.5),
                            temp=regime.temp if regime else 50.0,
                            lead_label=lead_label, lead_score=lead_score,
                        )
                        track_dict = _st.to_dict()
                        self._tracker_dirty = True
                        prepared_tracker = self._prepare_tracker_save_locked()
                except Exception:
                    track_dict = {}
            if prepared_tracker is not None:
                self._flush_tracker_payload(prepared_tracker)

            # 展示证据在既有评分与跟踪完成后单独计算，允许主评分因缺 VWAP 否决。
            if event.extra.get("open_low_display_source_valid") is True:
                display_patterns = detect_patterns(
                    price=event.price, day_open=event.day_open, day_low=event.day_low,
                    day_high=event.day_high, vwap=float(event.extra["open_low_display_vwap"]),
                    ma5=0.0, ma10=0.0, ma20=0.0, pct=event.pct, ret_std20=0.0,
                    vol_ratio=float(event.extra["open_low_display_vol_ratio"]), rs5=0.0, mkt_ret5=0.0,
                    min_vwap_cushion=_min_cushion if is_hygiene_ok else 0.0,
                    cushion_roll=_cushion_roll if is_hygiene_ok else None,
                )
                if PATTERN_OPEN_LOW_VWAP_SURGE in display_patterns and PATTERN_OPEN_LOW_VWAP_SURGE not in patterns:
                    patterns.append(PATTERN_OPEN_LOW_VWAP_SURGE)

            legacy_action = str((decision or {}).get("action") or "")
            if (is_hygiene_ok and event.trade_date == day and fusion.tier >= 2
                    and not fusion.veto_reason and self._tracks_source(source)):
                # observe持有影子锁：只投递证据，不能在此反向获取热榜状态锁。
                self._hot_pool_signal_queue.put((code, day, now, fusion.tier, fusion.rar, list(online_patterns)))
            legacy_buy = legacy_action in _BUY_ACTIONS
            fusion_buy = fusion.tier >= 2

            if legacy_buy and fusion_buy:
                divergence = "both_buy"
            elif fusion_buy:
                divergence = "fusion_only"
            elif legacy_buy:
                divergence = "legacy_only"
            else:
                divergence = "both_skip"

            snap_name = str((snap or {}).get("name") or "")

            # 策略观察源节流（保持在状态与组合更新之后；状态、档位、先锋变化 100% 落盘）
            if source == "strategy_observation":
                from ats.fusion.observation import observation_reason
                reason = observation_reason(event.extra.get("observation_evidence"))
                state_key = (
                    str(getattr(_tl, "status", "") or ""),
                    int(getattr(_tl, "confirm_n", 0) or 0),
                    int(fusion.tier),
                    str(lead_label),
                    reason,
                    launch_signal.get("type", "") if isinstance(launch_signal, dict) else "",
                    launch_signal.get("status", "") if isinstance(launch_signal, dict) else "",
                    launch_signal.get("permission", "") if isinstance(launch_signal, dict) else "",
                    PATTERN_OPEN_LOW_VWAP_SURGE in patterns,
                )
                probe_pct, probe_sig_bits = self._extract_observation_probe(row)
                with self._lock:
                    if reason or fusion.tier >= 2:
                        self._observation_active[code] = True
                    if fusion.tier >= 2:
                        self._observation_high_tier[code] = True
                    hb = self._observation_heartbeat if self._observation_high_tier.get(code) else self._observation_low_tier_heartbeat
                    if self._observation_state.get(code) != state_key:
                        self._observation_state[code] = state_key
                        self._observation_last_ts[code] = now
                        self._observation_last_probe[code] = (now, probe_pct, probe_sig_bits)
                    elif (self._observation_active.get(code)
                          and (now - self._observation_last_ts.get(code, 0.0)) >= hb):
                        self._observation_last_ts[code] = now
                        self._observation_last_probe[code] = (now, probe_pct, probe_sig_bits)
                    else:
                        self._stats["skipped_state"] = self._stats.get("skipped_state", 0) + 1
                        return None

            with self._lock:
                self._seq_no += 1
                seq = self._seq_no

            record = {
                "schema": 2,
                "writer_pid": os.getpid(),
                "writer_exe": os.path.basename(sys.executable or ""),
                "seq_no": seq,
                "session_id": self._session_id,
                "config_fingerprint": self._config_fingerprint,
                "ts": round(now, 3),
                "day": day,
                "code": code,
                "name": name or snap_name,
                "source": source,
                "price": round(float(price or 0.0), 3),
                "pct": round(float(pct), 3) if "pct" not in event.extra.get("missing", ()) else None,
                "pct_source": event.extra.get("pct_source"),
                "reported_pct": event.extra.get("reported_pct"),
                "quote_prev_close": event.extra.get("quote_prev_close"),
                "vwap": round(float(vwap or 0.0), 3),
                "trade_date": event.trade_date,
                "hit": bool(fusion.tier >= 2),
                "coverage": round(float(getattr(fusion, "coverage", 0.0) or 0.0), 3),
                "cuts": [list(item) if isinstance(item, (list, tuple)) else item for item in (active_cuts or self.engine.cuts)],
                "tier_floor": _floor,
                "event_snapshot": _slim_event_snapshot(event.to_dict()),
                "open_low_display_vwap": event.extra.get("open_low_display_vwap"),
                "open_low_display_vwap_source": event.extra.get("open_low_display_vwap_source"),
                "patterns": patterns,
                "launch_signal": launch_signal,
                "observation_evidence": event.extra.get("observation_evidence"),
                "counter_reclaim_first_ts": self._counter_reclaim_first.get(code),
                "reclaim_vwap3": round(_v3, 3),
                "reclaim_vwap5": round(_v5, 3),
                "reclaim_detail": {
                    "vwap3": round(_v3, 3), "vwap5": round(_v5, 3),
                    "vwap": round(event.vwap, 3),
                    "market_pct": event.extra.get("market_pct"),
                    "sector_pct": event.extra.get("sector_pct"),
                    "sector_resonance": event.sector_resonance,
                    "vol_ratio": _pick_float(row.get("ratio"), row.get("vol_ratio"), (snap or {}).get("vol_ratio")),
                    "velocity": event.velocity_pct,
                    "hold_ratio": event.extra.get("vwap_hold_ratio"),
                },
                "quote_timestamp": _pick_float((snap or {}).get("server_ts"), (snap or {}).get("ts"), row.get("server_ts")) or None,
                "sector": sector,
                "lead_label": lead_label,
                "lead_score": round(lead_score, 1),
                "is_leader": bool(event.is_leader),
                "is_structure_prejudged": float(event.extra.get("is_structure_prejudged") or (snap or {}).get("is_structure_prejudged") or 0.0),
                "wash_quality": float(event.extra.get("wash_quality") or (snap or {}).get("wash_quality") or 0.0),
                "prev_strong_vwap": float(event.extra.get("prev_strong_vwap") or (snap or {}).get("prev_strong_vwap") or 0.0),
                "is_prime_leader": 1.0 if _is_prime else 0.0,
                "struct_status": _tl.status,
                "struct_confirm_n": int(_tl.confirm_n),
                "struct_break_n": int(_tl.break_n),
                "struct_reason": _tl.reason,
                "struct": dict(
                    {
                        k_s: round(float(v_s), 3) if isinstance(v_s, (int, float)) else v_s
                        for k_s in ("is_structure_prejudged", "wash_quality", "prev_strong_vwap", "is_prime_leader", "close_over_vwap10", "underwater_depth_pct")
                        for v_s in [event.extra.get(k_s) or (snap or {}).get(k_s)]
                        if v_s
                    },
                    **{
                        "status": _tl.status,
                        "label": STATUS_LABEL.get(_tl.status, _tl.status),
                        "confirm_n": int(_tl.confirm_n),
                        "break_n": int(_tl.break_n),
                        "cushion_roll": round(float(_tl.cushion_roll), 2),
                        "cushion_now": round(float(_tl.cushion_now), 2),
                        "drawdown_pct": round(float(_tl.drawdown_pct), 2),
                        "reason": _tl.reason,
                    },
                ),
                "track": track_dict,
                "legacy": {
                    "action": legacy_action,
                    "reason": str((decision or {}).get("reason") or "")[:120],
                    "vetoed": bool(vetoed),
                    "veto_reason": str(veto_reason or "")[:80],
                },
                "fusion": fusion.to_dict(),
                "divergence": divergence,
                "regime": regime.to_dict() if regime else {},
                "missing": event.extra.get("missing", []),
            }

            prepared_obs_tracker = None
            with self._lock:
                from ats.fusion.observation import observation_reason
                if observation_reason(record.get("observation_evidence")):
                    self._strategy_observation_days[code] = day
                    self._tracker_dirty = True
                    prepared_obs_tracker = self._prepare_tracker_save_locked()
                self._stats["records"] += 1
                self._stats["tier_counts"][fusion.tier] = (
                    self._stats["tier_counts"].get(fusion.tier, 0) + 1
                )
                self._stats["divergence"][divergence] += 1
                for key in record["missing"]:
                    self._stats["missing"][key] = self._stats["missing"].get(key, 0) + 1
            if prepared_obs_tracker is not None:
                self._flush_tracker_payload(prepared_obs_tracker)

            self._append(record, day)
            return record

        except Exception as exc:
            with self._lock:
                self._stats["errors"] += 1
            logger.debug("[fusion] shadow observe failed %s: %s", code, exc)
            return None

    def _append(self, record: Dict[str, Any], day: str) -> None:
        from ats.fusion.source_identity import is_replay_record
        if is_replay_record(record):
            logger.warning("[fusion] 拒绝回放记录写入生产影子")
            return
        try:
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            return

        with self._lock:
            try:
                if self._fh is None or self._fh_day != day:
                    self._rotate(day)
                if self._written_today >= self._max_per_day:
                    self._max_records_truncated = True
                    return
                if self._fh is None:
                    self._dropped_write_count += 1
                    return
                self._fh.write(line + "\n")
                self._buf.append(line)
                self._written_today += 1
                now_ts = time.time()
                if len(self._buf) >= 10 or (now_ts - self._last_flush) >= 2.0:
                    self._fh.flush()
                    self._buf.clear()
                    self._last_flush = now_ts
            except Exception as exc:
                self._stats["errors"] += 1
                self._dropped_write_count += 1
                logger.debug("[fusion] 写影子日志失败: %s", exc)

    def _rotate(self, day: str) -> None:
        if self._fh is not None:
            self._fh.close()
        self._fh = None
        self._fh_day = day
        self._written_today = 0
        self._buf.clear()
        from ats.fusion.shadow_writer import open_writer
        self._fh = open_writer(self._log_dir, day)

    def flush(self) -> None:
        prepared = None
        with self._lock:
            try:
                if self._fh is not None:
                    self._fh.checkpoint()
                    self._buf.clear()
            except Exception:
                logger.exception("[fusion] 影子 flush 失败")
            prepared = self._prepare_tracker_save_locked(force=True)
        if prepared is not None:
            self._flush_tracker_payload(prepared)

    def close(self) -> None:
        self.stop_hot_pool_observer()
        from ats.fusion.hot_pool import (
            HOT_POOL_SHUTDOWN_TIMEOUT,
            flush_hot_pool_saves,
            is_snapshot_worker_alive,
            save_hot_pool_shutdown_snapshot,
            save_hot_pool_state_async,
        )
        settled = self._hot_pool_step_lock.acquire(timeout=5.0)
        try:
            if not settled:
                logger.error("[fusion] 热榜帧尚未退出；该帧结束时将补交最终状态")
            has_final_state = bool(self.hot_pool.current_trade_date and self.hot_pool.last_valid_ts > 0)
            worker_alive = is_snapshot_worker_alive()
            if has_final_state and worker_alive:
                save_hot_pool_state_async(self.hot_pool, self._log_dir)
            try:
                flushed = flush_hot_pool_saves(timeout=HOT_POOL_SHUTDOWN_TIMEOUT, allow_spawn=worker_alive)
            except TypeError:
                flushed = flush_hot_pool_saves(timeout=HOT_POOL_SHUTDOWN_TIMEOUT)
            if has_final_state and (not worker_alive or not flushed):
                if save_hot_pool_shutdown_snapshot(self.hot_pool, self._log_dir):
                    logger.info("[fusion] 热榜退出检查点已补写到本地: %s", self._log_dir)
                else:
                    logger.error("[fusion] 热榜退出检查点未确认本地持久化")
        finally:
            if settled:
                self._hot_pool_step_lock.release()
        try:
            self.write_checkpoint("EOF_CHECKPOINT")
        except Exception:
            pass
        prepared = None
        with self._lock:
            try:
                if self._fh is not None:
                    self._fh.flush()
                    self._fh.close()
            except Exception:
                self._stats["errors"] += 1
                logger.exception("[fusion] 影子退出落盘失败，保留待重试 writer")
            else:
                self._fh = None
            prepared = self._prepare_tracker_save_locked(force=True)
        if prepared is not None:
            self._flush_tracker_payload(prepared)

    @staticmethod
    def _is_offhours_snapshot_ts(ts: float) -> bool:
        try:
            dt = datetime.fromtimestamp(ts)
            day_str = dt.strftime("%Y-%m-%d")
            hhmm = dt.hour * 100 + dt.minute
            try:
                from JohnsonUtil import commonTips as cct
                is_trade = bool(cct.get_day_istrade_date(day_str))
            except Exception:
                is_trade = dt.weekday() < 5
            return (not is_trade) or hhmm < 915 or hhmm > 1505
        except Exception:
            return False

    def _prune_observation_days_locked(self, asof_day: str) -> None:
        if not asof_day or not self._strategy_observation_days:
            return
        from datetime import date
        try:
            cur = date.fromisoformat(asof_day)
        except ValueError:
            return
        stale = []
        for code, observed_day in self._strategy_observation_days.items():
            try:
                age = (cur - date.fromisoformat(str(observed_day))).days
            except (TypeError, ValueError):
                stale.append(code)
                continue
            if age < 0 or age > 9:
                stale.append(code)
        for code in stale:
            self._strategy_observation_days.pop(code, None)

    def _prepare_tracker_save_locked(self, force: bool = False) -> Optional[Tuple[int, Dict[str, Any]]]:
        if not self._tracker_loaded or not self._tracker_dirty:
            return None
        now = time.monotonic()
        offhours = self._is_offhours_snapshot_ts(time.time())
        if not force:
            if offhours:
                if getattr(self, "_tracker_post_close_saved_day", "") == self._day:
                    return None
            elif now - self._last_tracker_save < self._tracker_save_interval:
                return None
        self._prune_observation_days_locked(self._day)
        payload = self.tracker.build_payload(
            metadata={
                "day": self._day,
                "counter_reclaim_first": dict(self._counter_reclaim_first),
                "strategy_observation_days": dict(self._strategy_observation_days),
            }
        )
        self._tracker_save_seq += 1
        seq = self._tracker_save_seq
        self._last_tracker_save = now
        self._tracker_dirty = False
        if offhours:
            self._tracker_post_close_saved_day = self._day
        return seq, payload

    def _flush_tracker_payload(self, prepared: Tuple[int, Dict[str, Any]]) -> None:
        seq, payload = prepared
        try:
            with self._tracker_save_lock:
                if seq <= self._last_flushed_tracker_seq:
                    return
                self.tracker.write_payload(self._tracker_state_path, payload)
                self._last_flushed_tracker_seq = seq
        except Exception as exc:
            with self._tracker_save_lock:
                still_latest = seq > self._last_flushed_tracker_seq
            with self._lock:
                self._stats["errors"] += 1
                if still_latest:
                    self._tracker_dirty = True
            logger.warning("[fusion] 跟踪状态保存失败: %s", exc)

    def _save_tracker_locked(self, force: bool = False) -> None:
        prepared = self._prepare_tracker_save_locked(force=force)
        if prepared is None:
            return
        seq, payload = prepared
        try:
            with self._tracker_save_lock:
                if seq <= self._last_flushed_tracker_seq:
                    return
                self.tracker.write_payload(self._tracker_state_path, payload)
                self._last_flushed_tracker_seq = seq
        except Exception as exc:
            self._stats["errors"] += 1
            if seq > self._last_flushed_tracker_seq:
                self._tracker_dirty = True
            logger.warning("[fusion] 跟踪状态保存失败: %s", exc)

    def _load_tracker_states(self, asof_day: str) -> int:
        import glob

        pattern = os.path.join(self._log_dir, "tracker_state_live_strategy_*.json")
        paths = set(glob.glob(pattern))
        legacy = os.path.join(self._log_dir, "tracker_state_live_strategy.json")
        if os.path.isfile(legacy):
            paths.add(legacy)
        merged = {}
        if not hasattr(self, "_strategy_observation_days"):
            self._strategy_observation_days = {}
        for path in sorted(paths):
            candidate = RaceTracker()
            metadata: Dict[str, Any] = {}
            try:
                candidate.load(path, asof_day=asof_day, metadata=metadata)
            except Exception as exc:
                logger.warning("[fusion] 跟踪状态文件读取失败 %s: %s", os.path.basename(path), exc)
                continue
            observation_days = metadata.get("strategy_observation_days")
            if isinstance(observation_days, dict) and str(metadata.get("day") or "") <= asof_day:
                from datetime import date
                for code, observed_day in observation_days.items():
                    try:
                        age = (date.fromisoformat(asof_day) - date.fromisoformat(observed_day)).days
                        if 0 <= age <= 9 and len(code) == 6 and code.isdigit():
                            self._strategy_observation_days[code] = max(
                                observed_day, self._strategy_observation_days.get(code, observed_day))
                    except (TypeError, ValueError):
                        continue
            if metadata.get("day") == asof_day:
                first_map = metadata.get("counter_reclaim_first")
                if isinstance(first_map, dict):
                    for code, raw_ts in first_map.items():
                        try:
                            first_ts = float(raw_ts)
                        except (TypeError, ValueError):
                            continue
                        if first_ts <= 0:
                            continue
                        key = str(code).zfill(6)
                        current_ts = self._counter_reclaim_first.get(key)
                        if current_ts is None or first_ts < current_ts:
                            self._counter_reclaim_first[key] = first_ts
            for code, state in candidate._states.items():
                current = merged.get(code)
                if current is None or state.last_ts > current.last_ts:
                    merged[code] = state
        self.tracker._states.update(merged)
        return len(merged)

    def observation_codes(self, asof_day: str):
        from datetime import date
        with self._lock:
            if not self._tracker_loaded:
                self._load_tracker_states(asof_day)
                self._tracker_loaded = True
            return {code for code, observed_day in self._strategy_observation_days.items()
                    if 0 <= (date.fromisoformat(asof_day) - date.fromisoformat(observed_day)).days <= 9}

    @staticmethod
    def _extract_observation_probe(row: Dict[str, Any]) -> Tuple[float, int]:
        if not isinstance(row, dict):
            return 0.0, 0
        raw_pct = row.get("percent")
        if raw_pct is None or (isinstance(raw_pct, float) and not (raw_pct == raw_pct)):
            raw_pct = row.get("change_pct")
        try:
            pct = float(raw_pct if raw_pct is not None else 0.0)
        except (TypeError, ValueError):
            pct = 0.0
        if not (pct == pct):  # NaN
            pct = 0.0
        sig_bits = 0
        for idx, key in enumerate(("sig_bottom", "sig_launch", "sig_start", "has_bottom_base")):
            val = row.get(key)
            if val == 1 or val is True:
                sig_bits |= (1 << idx)
        return pct, sig_bits

    def should_skip_observation_enrich(self, code: str, row: Dict[str, Any], now: float) -> bool:
        """纯低阶静止观察股在重评间隔内且涨幅/信号位未变时，跳过昂贵的特征富化与重复评估。"""
        if not code:
            return False
        day = today_str(now)
        pct, sig_bits = self._extract_observation_probe(row)
        with self._lock:
            if day != self._day or code not in self._observation_state or self._observation_high_tier.get(code):
                self._observation_last_probe[code] = (now, pct, sig_bits)
                return False
            prev = self._observation_last_probe.get(code)
            if prev is not None and sig_bits == prev[2] and abs(pct - prev[1]) < 0.6:
                if pct < 2.0:
                    if (now - prev[0]) < self._observation_recheck_interval:
                        self._stats["skipped_precheck"] = self._stats.get("skipped_precheck", 0) + 1
                        return True
                elif prev[1] >= 2.0:
                    # 已处于 >=2.0% 横盘状态的低阶股采用 60s 冷却，避免普涨行情下每轮穿透全量富化；
                    # 由 <2.0% 向上突破 >=2.0% 或涨幅变动 >=0.6% 时仍立即放行。
                    if (now - prev[0]) < min(60.0, self._observation_recheck_interval):
                        self._stats["skipped_precheck"] = self._stats.get("skipped_precheck", 0) + 1
                        return True
            self._observation_last_probe[code] = (now, pct, sig_bits)
            return False

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            out = json.loads(json.dumps(self._stats))
            out["log_dir"] = self._log_dir
            out["written_today"] = self._written_today
            out["seq_no"] = self._seq_no
            out["session_id"] = self._session_id
            out["dropped_write_count"] = self._dropped_write_count
            out["max_records_truncated"] = self._max_records_truncated
        out["portfolio"] = {
            "total_size_pct": self.bus.total_size_pct(),
            "positions": len(self.bus.portfolio()),
            "l4": sum(1 for d in self.bus.portfolio() if d.get("tier") == 4),
        }
        out["cuts"] = [list(c) for c in self.current_cuts()]
        out["rar_samples"] = len(self._rar_samples)
        return out

    def top(self, n: int = 10) -> List[Dict[str, Any]]:
        return [d.to_dict() for d in self.bus.top(n)]

    def start_hot_pool_observer(self) -> None:
        from ats.fusion.hot_pool import _is_running_pytest
        if _is_running_pytest() or not self.cfg.get("hot_pool_observer_enabled", True):
            return
        with self._hot_pool_observer_guard:
            current = getattr(self, "_hot_pool_observer_thread", None)
            if self._hot_pool_observer_stop.is_set() or (current is not None and current.is_alive()):
                return
            from ats.fusion.hot_pool_feed import run_observer
            self._hot_pool_observer_thread = threading.Thread(target=run_observer,
                args=(self, self._hot_pool_observer_stop), name="HotPoolQuotes", daemon=True)
            self._hot_pool_observer_thread.start()

    def stop_hot_pool_observer(self) -> None:
        event = getattr(self, "_hot_pool_observer_stop", None)
        if event is not None:
            event.set()  # 不在UI或影子锁中等待网络线程退出。

    def _poll_hot_pool_history(self, day: str, now: float) -> None:
        """后台只构造历史；状态合并留在热榜写入线程，避免并发换日/覆盖新帧。"""
        from ats.fusion.hot_pool import _is_running_pytest
        if _is_running_pytest() or not self.cfg.get("hot_pool_history_enabled", True):
            return
        job = getattr(self, "_hot_pool_history_job", None)
        if job is not None:
            thread, result, requested_day = job
            if thread.is_alive():
                return
            self._hot_pool_history_job = None
            if requested_day == day:
                history, diagnostics = result.get("value", ({}, {"status": "failed"}))
                self.hot_pool.merge_observation_history(history, day, now, diagnostics)
                if diagnostics.get("status") == "complete":
                    self._hot_pool_history_loaded_day = day
                logger.info("[HotPoolHistory] day=%s diagnostics=%s", day, diagnostics)
        if (getattr(self, "_hot_pool_history_loaded_day", "") == day
                or now - getattr(self, "_hot_pool_history_attempt_ts", 0.0) < 60.0):
            return
        self._hot_pool_history_attempt_ts = now
        with self.hot_pool._state_lock:
            self.hot_pool.history_diagnostics = dict(status="loading", asof_ts=now)
        result = {}

        def load_history():
            try:
                from ats.fusion.context import get_daily_context
                from ats.fusion.hot_pool_history import build_history
                from ats.fusion.replay import DayReplay, default_cache_path
                from ats.fusion.hot_pool import load_hot_pool_state
                import glob
                context = get_daily_context()
                path = default_cache_path()
                history = {}
                diagnostics = dict(status="unavailable", error="minute_cache_or_daily_missing")
                if path and context.ok:
                    replay = DayReplay(cache_path=path)
                    if replay.cache:
                        history, diagnostics = build_history(replay, context, now, self._root)
                    else:
                        diagnostics["error"] = "minute_cache_unreadable"
                diagnostics["cache_path"] = path
                # 接续旧热榜实际观察轨迹；分钟代理与实盘首次发现保持区分。
                from ats.fusion.hot_pool_history import merge_day
                paths = sorted(glob.glob(os.path.join(self._log_dir, "hot_pool_????-??-??.json")))
                paths = [p for p in paths if os.path.basename(p)[9:-5] <= day][-10:]
                archived_days = []
                for saved_path in paths:
                    saved_day = os.path.basename(saved_path)[9:-5]
                    saved = load_hot_pool_state(saved_day, self._log_dir)
                    if saved is None:
                        continue
                    archived_days.append(saved_day)
                    for code, rows in saved.observation_history.items():
                        by_day = {r["trade_date"]: r for r in history.get(code, [])}
                        for row in rows:
                            if row.get("last_ts", 0) <= now:
                                old = by_day.get(row["trade_date"])
                                by_day[row["trade_date"]] = merge_day(old, row) if old else row
                        history[code] = sorted(by_day.values(), key=lambda r: r["trade_date"])[-10:]
                diagnostics["days"] = sorted(set(diagnostics.get("days") or []) | set(archived_days))[-10:]
                diagnostics["codes"] = len(history)
                if history and diagnostics["status"] == "unavailable":
                    diagnostics["status"] = "archived_only"
                result["value"] = (history, diagnostics)
            except Exception as exc:
                result["value"] = ({}, dict(status="failed", error=str(exc)))
                logger.warning("[HotPoolHistory] history recovery failed day=%s", day, exc_info=True)

        thread = threading.Thread(target=load_history, name="HotPoolHistory", daemon=True)
        self._hot_pool_history_job = (thread, result, day)
        thread.start()

    def _maybe_precompute_daily_open_low(self, df_all_data: Any, now: float) -> None:
        """每日首次完整 TK 全表帧到来时，轻量向量化预计算近 K 日开盘≈最低统计并原子发布。"""
        if df_all_data is None or (hasattr(df_all_data, "empty") and df_all_data.empty):
            return
        if not hasattr(df_all_data, "columns") or not hasattr(df_all_data, "index"):
            return
        source = getattr(df_all_data, "attrs", {}).get("quote_source")
        if source == "sina_observer_readonly":
            return
        day = today_str(now)
        if not day:
            return
        if day <= getattr(self, "_daily_open_low_completed_day", ""):
            return

        cols = set(df_all_data.columns)
        for date_col in ("dt", "trade_date", "date"):
            if date_col in cols:
                ser = df_all_data[date_col]
                if ser.isna().any():
                    return
                if not ser.eq(day).all() and not ser.astype(str).str.strip().str[:10].eq(day).all():
                    return
                break
        else:
            return

        max_k = 5
        try:
            from JohnsonUtil import commonTips as cct
            max_k = max(1, int(getattr(cct, "compute_lastdays", 5) or 5))
        except Exception:
            max_k = 5

        k = 0
        for d in range(1, max_k + 1):
            if {f"lasto{d}d", f"lastl{d}d", f"lasth{d}d", f"lastp{d}d"}.issubset(cols):
                k = d
            else:
                break
        if k < 1:
            return

        # 未获得完整股票集合和历史窗口的明确证明时，不能封存当日。
        attrs = getattr(df_all_data, "attrs", {})
        expected_codes = attrs.get("daily_open_low_expected_codes")
        expected_window = attrs.get("daily_open_low_expected_window")
        complete = False
        if (attrs.get("daily_open_low_complete") is True and attrs.get("daily_open_low_immutable") is True
                and isinstance(expected_codes, (list, tuple, set))):
            try:
                expected = {str(c).split(".")[0].zfill(6) for c in expected_codes}
                actual = {str(c).split(".")[0].zfill(6) for c in df_all_data.index}
                complete = bool(expected and expected == actual and int(expected_window) >= max_k and k >= int(expected_window))
            except (TypeError, ValueError):
                complete = False

        # 未证明完整的帧仍可增量更新；内容不变时避免逐帧重算。
        relevant = [date_col] + [f"last{kind}{d}d" for d in range(1, k + 1)
                                 for kind in ("o", "l", "h", "p")]
        if f"lastp{k + 1}d" in cols:
            relevant.append(f"lastp{k + 1}d")
        fingerprint = None
        try:
            digest = hashlib.blake2b(digest_size=16)
            digest.update(pd.util.hash_pandas_object(df_all_data.index, index=False).to_numpy(copy=False).tobytes())
            for column in relevant:
                values = df_all_data[column].to_numpy(copy=False)
                digest.update(column.encode("utf-8"))
                digest.update(str(values.dtype).encode("ascii"))
                if values.dtype.hasobject:
                    digest.update(pd.util.hash_pandas_object(df_all_data[column], index=False).to_numpy(copy=False).tobytes())
                else:
                    digest.update(values.tobytes())
            fingerprint = (day, k, complete, digest.digest())
        except Exception as exc:
            logger.debug("[FusionShadow] 日线帧无法生成签名，回退正常计算: %s", exc)

        lock = getattr(self, "_daily_open_low_lock", None)
        if lock is None:
            lock = self._daily_open_low_lock = threading.Lock()
            self._daily_open_low_in_flight = set()
            self._daily_open_low_completed_day = ""
            self._daily_open_low_state = ("", {})
            self._daily_open_low_perf = {}
            self._daily_open_low_fingerprint = None

        with lock:
            if day <= self._daily_open_low_completed_day or day in self._daily_open_low_in_flight:
                return
            if fingerprint is not None and fingerprint == getattr(self, "_daily_open_low_fingerprint", None):
                return
            self._daily_open_low_in_flight.add(day)

        local_summary: Dict[str, Dict[str, Any]] = {}
        perf_metrics: Dict[str, float] = {}
        success = False
        try:
            try:
                t0 = time.perf_counter()
                codes_raw = [str(idx).split(".")[0].zfill(6) for idx in df_all_data.index]
                o_arrs: List[np.ndarray] = []
                l_arrs: List[np.ndarray] = []
                h_arrs: List[np.ndarray] = []
                c_arrs: List[np.ndarray] = []
                c_next_arrs: List[Optional[np.ndarray]] = []
                for d in range(1, k + 1):
                    o_arrs.append(pd.to_numeric(df_all_data[f"lasto{d}d"], errors="coerce").to_numpy(dtype=np.float64, copy=False))
                    l_arrs.append(pd.to_numeric(df_all_data[f"lastl{d}d"], errors="coerce").to_numpy(dtype=np.float64, copy=False))
                    h_arrs.append(pd.to_numeric(df_all_data[f"lasth{d}d"], errors="coerce").to_numpy(dtype=np.float64, copy=False))
                    c_arrs.append(pd.to_numeric(df_all_data[f"lastp{d}d"], errors="coerce").to_numpy(dtype=np.float64, copy=False))
                    next_col = f"lastp{d + 1}d"
                    if next_col in cols:
                        c_next_arrs.append(pd.to_numeric(df_all_data[next_col], errors="coerce").to_numpy(dtype=np.float64, copy=False))
                    else:
                        c_next_arrs.append(None)
                t1 = time.perf_counter()

                n_rows = len(df_all_data)
                valid_cnt = np.zeros(n_rows, dtype=np.int32)
                rising_cnt = np.zeros(n_rows, dtype=np.int32)
                bullish_cnt = np.zeros(n_rows, dtype=np.int32)
                prev1_rising = np.zeros(n_rows, dtype=bool)
                prev1_bullish = np.zeros(n_rows, dtype=bool)
                for idx_d in range(k):
                    O_d, L_d, H_d, C_d, C_next = (
                        o_arrs[idx_d], l_arrs[idx_d], h_arrs[idx_d], c_arrs[idx_d], c_next_arrs[idx_d]
                    )
                    valid_d = (
                        np.isfinite(O_d) & np.isfinite(L_d) & np.isfinite(H_d) & np.isfinite(C_d)
                        & (O_d > 0.0) & (L_d > 0.0) & (H_d > L_d) & (L_d <= O_d) & (O_d <= H_d)
                    )
                    diff_cents = np.rint(O_d * 100.0) - np.rint(L_d * 100.0)
                    open_low_d = valid_d & (diff_cents >= 0.0) & (diff_cents <= 1.0)
                    bullish_d = open_low_d & (C_d > O_d)
                    if C_next is not None:
                        has_next = np.isfinite(C_next) & (C_next > 0.0)
                        rising_d = open_low_d & ((C_d > O_d) | (has_next & (C_d > C_next)))
                    else:
                        rising_d = bullish_d
                    valid_cnt += valid_d.astype(np.int32)
                    bullish_cnt += bullish_d.astype(np.int32)
                    rising_cnt += rising_d.astype(np.int32)
                    if idx_d == 0:
                        prev1_rising = rising_d
                        prev1_bullish = bullish_d
                t2 = time.perf_counter()

                valid_list = valid_cnt.tolist()
                rising_list = rising_cnt.tolist()
                bullish_list = bullish_cnt.tolist()
                p1_r_list = prev1_rising.tolist()
                p1_b_list = prev1_bullish.tolist()
                for i, c6 in enumerate(codes_raw):
                    if c6 in local_summary:
                        continue
                    vd = valid_list[i]
                    if vd == 0:
                        local_summary[c6] = {"status": "unknown", "trade_date": day}
                    else:
                        local_summary[c6] = {
                            "status": "ok",
                            "window": int(vd),
                            "total_k": int(k),
                            "rising_days": int(rising_list[i]),
                            "bullish_days": int(bullish_list[i]),
                            "prev1_rising": bool(p1_r_list[i]),
                            "prev1_bullish": bool(p1_b_list[i]),
                            "trade_date": day,
                        }
                t3 = time.perf_counter()
                perf_metrics = {
                    "extract_ms": round((t1 - t0) * 1000.0, 3),
                    "compute_ms": round((t2 - t1) * 1000.0, 3),
                    "bind_ms": round((t3 - t2) * 1000.0, 3),
                    "total_ms": round((t3 - t0) * 1000.0, 3),
                    "rows": n_rows,
                    "k": k,
                }
                success = True
            except Exception as exc:
                logger.warning("[FusionShadow] 日线光脚预计算异常 day=%s: %s", day, exc, exc_info=True)
        finally:
            with lock:
                self._daily_open_low_in_flight.discard(day)
                if success and day >= self._daily_open_low_completed_day:
                    old_day, old_summary = self._daily_open_low_state
                    if old_day <= day:
                        merged = dict(old_summary) if old_day == day and not complete else {}
                        # 当前帧明确包含的股票，以新值为准；无效数据不能被旧值掩盖。
                        merged.update(local_summary)
                        self._daily_open_low_state = (day, merged)
                        if complete:
                            self._daily_open_low_completed_day = day
                        self._daily_open_low_fingerprint = fingerprint
                        self._daily_open_low_perf = perf_metrics

    def get_daily_open_low_info(self, code: str, expected_day: str) -> Dict[str, Any]:
        """按代码读取当日日线光脚预计算摘要，读取端严格核对 trade_date == expected_day。"""
        state_day, summary_map = getattr(self, "_daily_open_low_state", ("", {}))
        if not expected_day or state_day != expected_day or not isinstance(summary_map, dict):
            return {"status": "unknown"}
        c6 = str(code).split(".")[0].zfill(6)
        entry = summary_map.get(c6)
        if not isinstance(entry, dict) or entry.get("trade_date") != expected_day:
            return {"status": "unknown"}
        return dict(entry)

    def step_hot_pool(self, df_all_data: Any, now: float) -> None:
        """快报价与慢扫描共用单写者锁；新快报价不能被旧扫描快照遮盖。"""
        stop_event = getattr(self, "_hot_pool_observer_stop", None)
        if stop_event is not None and stop_event.is_set():
            return
        self._maybe_precompute_daily_open_low(df_all_data, now)
        source = getattr(df_all_data, "attrs", {}).get("quote_source")
        if (source != "sina_observer_readonly"
                and 0 <= now - getattr(self, "_hot_pool_observer_last_success", 0.0) < 30):
            return
        lock = getattr(self, "_hot_pool_step_lock", None)
        if lock is None:
            lock = self._hot_pool_step_lock = threading.Lock()
        if not lock.acquire(blocking=False):
            return
        try:
            if stop_event is not None and stop_event.is_set():
                return
            errors_before = getattr(self, "_step_hot_pool_err_cnt", 0)
            self._step_hot_pool_frame(df_all_data, now)
            if (source == "sina_observer_readonly"
                    and getattr(self.hot_pool, "last_valid_ts", 0) == now
                    and getattr(self, "_step_hot_pool_err_cnt", 0) == errors_before
                    and getattr(self.hot_pool, "frame_diagnostics", {}).get("fresh_quote_count", 0)):
                self._hot_pool_observer_last_success = now
        finally:
            if stop_event is not None and stop_event.is_set() and self.hot_pool.last_valid_ts > 0:
                from ats.fusion.hot_pool import save_hot_pool_state_async
                save_hot_pool_state_async(self.hot_pool, self._log_dir)
            lock.release()

    def _step_hot_pool_frame(self, df_all_data: Any, now: float) -> None:
        """驱动梯度热榜持续跟踪（独立观察层，绝不下单，不改既有决策与执行）。"""
        if df_all_data is None or (hasattr(df_all_data, "empty") and df_all_data.empty):
            return
        try:
            day = today_str(now)
            quote_source = df_all_data.attrs.get("quote_source") or "live_snapshot"
            # 1. 跨日重置与盘前种子初始化 (闭合同日崩溃恢复)
            if self._hot_pool_seeded_day != day:
                from ats.fusion.hot_pool import HotPoolState, HotPoolCalibratedConfig, load_hot_pool_state, load_previous_day_carry_states
                if getattr(self, "_hot_pool_prepared_day", "") != day:
                    recovered = load_hot_pool_state(day, self._log_dir)
                    if (recovered is not None and recovered.current_trade_date == day
                            and (recovered.candidates or recovered.seats)):
                        self.hot_pool = recovered
                        if recovered.premarket_seed_completed:
                            self._hot_pool_seeded_day = day
                        logger.info("[FusionShadow] 已恢复当日热榜: %s, 候选数=%d", day, len(recovered.candidates))
                    else:
                        self.hot_pool = HotPoolState(config=HotPoolCalibratedConfig())
                        previous = load_previous_day_carry_states(day, self._log_dir)
                        if previous:
                            self.hot_pool.carry_from_previous_day(day, previous, carry_ts=now)
                    self.hot_pool.alert_callback = self.alert_callback
                    self._hot_pool_prepared_day = day
                if self._hot_pool_seeded_day != day:
                    from ats.fusion.context import get_daily_context
                    d_ctx = get_daily_context()
                    if d_ctx and getattr(d_ctx, "ok", False):
                        codes = [str(c).split(".")[0].zfill(6) for c in df_all_data.index]
                        self.hot_pool.seed_from_daily_context(day, codes, lambda c, d: d_ctx.asof(c, d), seed_ts=now)
                        with self.hot_pool._state_lock:
                            self.hot_pool.premarket_seed_completed = True
                        self._hot_pool_seeded_day = day

            self._poll_hot_pool_history(day, now)
            pending_signals = getattr(self, "_hot_pool_signal_queue", None)
            deferred_signals = []
            if pending_signals is not None:
                for _ in range(4096):
                    try:
                        signal = pending_signals.get_nowait()
                    except Empty:
                        break
                    if signal[2] > now:
                        deferred_signals.append(signal)
                    else:
                        self.hot_pool.record_gradient_observation(*signal)
                for signal in deferred_signals:
                    pending_signals.put(signal)

            # 2. 构造快照字典与实盘观察证据链 (包含逐股行情时间戳与真实量价门禁)
            quotes_map = {}
            obs_evidence_map = {}
            df_work = (
                df_all_data[~df_all_data.index.duplicated(keep="first")]
                if not df_all_data.index.is_unique
                else df_all_data
            )
            idx_list = df_work.index.tolist()
            cols = df_work.columns

            def _extract_col_list(frame: Any, col_name: Optional[str]) -> Optional[List[Any]]:
                if not col_name or col_name not in cols:
                    return None
                obj = frame[col_name]
                if isinstance(obj, pd.DataFrame):
                    obj = obj.iloc[:, 0]
                return obj.tolist()

            px_col = "trade" if "trade" in cols else ("price" if "price" in cols else ("close" if "close" in cols else None))
            pct_col = "percent" if "percent" in cols else ("pct" if "pct" in cols else None)
            amt_col = "turnover" if "turnover" in cols else ("amount" if "amount" in cols else None)
            v_px = _extract_col_list(df_work, px_col)
            v_pct = _extract_col_list(df_work, pct_col)
            v_vw = _extract_col_list(df_work, "vwap")
            v_vol = _extract_col_list(df_work, "vol")
            v_volume = _extract_col_list(df_work, "volume")
            attrs = df_all_data.attrs
            ratio_semantics = str(attrs.get("ratio_semantics") or "").strip().lower()
            volume_unit = str(attrs.get("volume_unit") or "").strip().lower()
            vol_unit = str(attrs.get("vol_unit") or
                           (volume_unit if v_volume is None else "")).strip().lower()
            volume_ratio_source_attr = attrs.get("volume_ratio_source")
            selection_evidence_map = attrs.get("selection_evidence") or {}
            v_ratio_lists = [(name, _extract_col_list(df_work, name)) for name in ("vol_ratio", "volume_ratio")
                             if name in cols]
            v_legacy_ratio = _extract_col_list(df_work, "ratio")
            v_open = _extract_col_list(df_work, "open")
            v_low = _extract_col_list(df_work, "low")
            v_high = _extract_col_list(df_work, "high")
            # 真实成交额：优先取新浪原生的 'turnover' (元)，若无则尝试 'amount'
            v_amount = _extract_col_list(df_work, amt_col)
            date_lists = [_extract_col_list(df_work, d) for d in ("dt", "trade_date", "date") if d in cols]
            timestamp_columns = [(k, df_work[k]) for k in
                                 ("server_ts", "ticktime", "timestamp", "time", "timel")
                                 if k in cols]
            timestamp_lists = [(k, _extract_col_list(df_work, k)) for k, _ in timestamp_columns]
            v_hist_ratio = _extract_col_list(df_work, "history_volume_ratio")
            v_sig_bot = _extract_col_list(df_work, "sig_bottom")
            v_sig_launch = _extract_col_list(df_work, "sig_launch")
            v_sig_start = _extract_col_list(df_work, "sig_start")
            v_base = _extract_col_list(df_work, "has_bottom_base")
            if (not timestamp_lists or (v_vw is None and v_amount is None)) and getattr(self, "_hot_pool_source_warned_day", "") != day:
                self._hot_pool_source_warned_day = day
                logger.warning("[FusionShadow] 热榜缺少报价时间或成交额/VWAP: time=%s vwap=%s amount=%s",
                               bool(timestamp_lists), v_vw is not None, v_amount is not None)

            def _to_float_scalar(val: Any, default: float = 0.0) -> float:
                if val is None:
                    return default
                if isinstance(val, (int, float)):
                    return float(val) if math.isfinite(val) else default
                try:
                    f = float(val)
                    return f if math.isfinite(f) else default
                except Exception:
                    return default

            def _parse_signal_val(val: Any) -> int:
                if val is None:
                    return 0
                if isinstance(val, (int, float)):
                    return 1 if math.isfinite(val) and val > 0.0 else 0
                if isinstance(val, (np.integer, np.floating)):
                    fv = float(val)
                    return 1 if math.isfinite(fv) and fv > 0.0 else 0
                if isinstance(val, str):
                    return 1 if val.strip().lower() in ("1", "true", "t", "yes") else 0
                try:
                    if pd.isna(val):
                        return 0
                    s = str(val).strip().lower()
                    return 1 if s in ("1", "true", "t", "yes") else 0
                except Exception:
                    return 0

            def _is_two_dec(val: float) -> bool:
                return math.isfinite(val) and val > 0.0 and abs(val * 100.0 - round(val * 100.0)) <= 1e-4

            _ts_str_cache: Dict[str, float] = {}
            _ts_day_cache: Dict[float, str] = {}
            row_errors = 0
            for i, idx_c in enumerate(idx_list):
                c6 = str(idx_c).split(".")[0].zfill(6)
                try:
                    px = _to_float_scalar(v_px[i], 0.0) if v_px is not None else 0.0
                    if px <= 0.0:
                        continue
                    pct_val = _to_float_scalar(v_pct[i], float("nan")) if v_pct is not None else float("nan")
                    if not math.isfinite(pct_val):
                        continue
                    raw_vol = _to_float_scalar(v_vol[i], 0.0) if v_vol is not None else 0.0
                    raw_volume = _to_float_scalar(v_volume[i], 0.0) if v_volume is not None else 0.0
                    amt_val = _to_float_scalar(v_amount[i], 0.0) if v_amount is not None else 0.0
                    raw_vw = _to_float_scalar(v_vw[i], 0.0) if v_vw is not None else 0.0
                    raw_open = _to_float_scalar(v_open[i], 0.0) if v_open is not None else 0.0
                    raw_low = _to_float_scalar(v_low[i], 0.0) if v_low is not None else 0.0
                    raw_high = _to_float_scalar(v_high[i], 0.0) if v_high is not None else 0.0
                    low_val = raw_low if raw_low > 0.0 else px
                    high_val = raw_high if raw_high > 0.0 else px

                    def _price_in_range(value: float) -> bool:
                        return low_val > 0.0 and low_val * 0.95 <= value <= high_val * 1.05

                    vol_val = 0.0
                    volume_source = "unavailable"
                    amount_vwap = 0.0
                    if raw_vol > 0.0:
                        vol_val, volume_source = raw_vol, "vol"
                        if vol_unit == "lots":
                            vol_val, volume_source = raw_vol * 100.0, "vol_lots_normalized"
                        elif vol_unit != "shares" and amt_val > 0.0 and not _price_in_range(amt_val / raw_vol):
                            if _price_in_range(amt_val / (raw_vol * 100.0)):
                                vol_val, volume_source = raw_vol * 100.0, "vol_lots_inferred_normalized"
                        if amt_val > 0.0 and vol_val > 0.0:
                            amount_vwap = amt_val / vol_val
                    elif v_vol is None and raw_volume > 0.0:
                        if volume_unit in ("shares", "lots"):
                            multiplier = 100.0 if volume_unit == "lots" else 1.0
                            vol_val = raw_volume * multiplier
                            volume_source = "volume_unit_{}_{}".format(volume_unit,
                                "normalized" if multiplier == 100.0 else "accepted")
                        # 旧管线的小数值volume可能是虚拟量比，不能凭金额巧合推断成真实量。
                        elif raw_volume > 500.0 and amt_val > 0.0 and _price_in_range(amt_val / raw_volume):
                            vol_val, volume_source = raw_volume, "volume_amount_vwap_shares"
                        elif raw_volume > 500.0 and amt_val > 0.0 and _price_in_range(amt_val / (raw_volume * 100.0)):
                            vol_val, volume_source = raw_volume * 100.0, "volume_amount_vwap_lots_normalized"
                        if amt_val > 0.0 and vol_val > 0.0:
                            amount_vwap = amt_val / vol_val
                    vw_val = 0.0
                    vwap_source = "unavailable"
                    if raw_vw > 0.0 and _price_in_range(raw_vw):
                        vw_val = raw_vw
                        vwap_source = "explicit"
                    elif amount_vwap > 0.0 and _price_in_range(amount_vwap):
                        vw_val = amount_vwap
                        vwap_source = "amount_vol"

                    r_val, ratio_source = 0.0, "unavailable"
                    for ratio_name, ratio_vals in v_ratio_lists:
                        candidate = _to_float_scalar(ratio_vals[i], float("nan"))
                        if math.isfinite(candidate) and candidate >= 0.0:
                            r_val, ratio_source = candidate, volume_ratio_source_attr or ratio_name
                            break
                    if ratio_source == "unavailable" and ratio_semantics == "volume_ratio" and v_legacy_ratio is not None:
                        candidate = _to_float_scalar(v_legacy_ratio[i], float("nan"))
                        if math.isfinite(candidate) and candidate >= 0.0:
                            r_val, ratio_source = candidate, "ratio_attr_volume_ratio"
                    if (ratio_source == "unavailable" and v_vol is not None and v_volume is not None
                            and raw_volume > 0.0 and raw_volume <= 500.0 and raw_vol > 500.0
                            and not np.isclose(raw_volume, raw_vol)):
                        r_val, ratio_source = raw_volume, "legacy_virtual_volume_ratio"
                    turnover_pct = None
                    if v_legacy_ratio is not None and ratio_semantics != "volume_ratio":
                        candidate = _to_float_scalar(v_legacy_ratio[i], float("nan"))
                        if math.isfinite(candidate):
                            turnover_pct = candidate
                            if ratio_source == "unavailable":
                                ratio_source = "turnover_pct_unusable_for_volume_ratio"
                    op_val = raw_open if raw_open > 0.0 else px

                    row_trade_day = ""
                    for d_vals in date_lists:
                        raw_day = d_vals[i]
                        if raw_day is not None and raw_day is not pd.NaT and pd.notna(raw_day):
                            s_day = str(raw_day).strip()
                            if s_day:
                                row_trade_day = s_day[:10]
                                break

                    # 使用报价自带的时间戳；若是时分秒字符串则结合当前交易日对齐完整绝对时刻
                    ts_val = 0.0
                    timestamp_source = "unavailable"
                    for ts_name, ts_vals in timestamp_lists:
                        raw_ts = ts_vals[i]
                        if raw_ts is None or raw_ts is pd.NaT:
                            continue
                        if isinstance(raw_ts, float):
                            if not math.isfinite(raw_ts):
                                continue
                            ts_val = raw_ts / 1000.0 if raw_ts > 1e12 else raw_ts
                        elif isinstance(raw_ts, int):
                            ts_val = float(raw_ts)
                            if ts_val > 1e12:
                                ts_val /= 1000.0
                        elif isinstance(raw_ts, (np.integer, np.floating)):
                            fv = float(raw_ts)
                            if not math.isfinite(fv):
                                continue
                            ts_val = fv / 1000.0 if fv > 1e12 else fv
                        elif isinstance(raw_ts, pd.Timestamp):
                            ts_val = raw_ts.to_pydatetime().timestamp()
                        else:
                            if pd.isna(raw_ts):
                                continue
                            s_ts = str(raw_ts).strip()
                            if s_ts[:4].isdigit() and len(s_ts) >= 10:
                                cached_ts = _ts_str_cache.get(s_ts)
                                if cached_ts is None:
                                    try:
                                        cached_ts = pd.Timestamp(s_ts).to_pydatetime().timestamp()
                                    except (ValueError, TypeError, OverflowError):
                                        cached_ts = 0.0
                                    _ts_str_cache[s_ts] = cached_ts
                                ts_val = cached_ts
                            elif ":" in s_ts and len(s_ts) <= 8 and day:
                                quote_day = row_trade_day or day
                                full_ts = f"{quote_day} {s_ts}"
                                cached_ts = _ts_str_cache.get(full_ts)
                                if cached_ts is None:
                                    try:
                                        cached_ts = pd.Timestamp(full_ts).to_pydatetime().timestamp()
                                    except (ValueError, TypeError, OverflowError):
                                        cached_ts = 0.0
                                    _ts_str_cache[full_ts] = cached_ts
                                ts_val = cached_ts
                        if math.isfinite(ts_val) and ts_val > 0.0:
                            timestamp_source = ts_name
                            break
                    if not math.isfinite(ts_val):
                        ts_val = 0.0

                    # 真实新鲜度判定：时间戳在 60s 以内、同日且原始开低高满足精度与有序性方可核验光脚
                    row_date_ok = (not row_trade_day) or (row_trade_day == day)
                    ts_day_str = ""
                    if ts_val > 0.0:
                        ts_day_str = _ts_day_cache.get(ts_val)
                        if ts_day_str is None:
                            ts_day_str = today_str(ts_val)
                            _ts_day_cache[ts_val] = ts_day_str
                    is_ts_fresh = (
                        ts_val > 0.0
                        and abs(now - ts_val) <= 60.0
                        and ts_day_str == day
                        and row_date_ok
                    )

                    open_low_verified = bool(
                        is_ts_fresh
                        and raw_open > 0.0 and raw_low > 0.0 and raw_high > 0.0
                        and _is_two_dec(raw_open) and _is_two_dec(raw_low) and _is_two_dec(raw_high)
                        and raw_low <= raw_open <= raw_high
                    )

                    quotes_map[c6] = {
                        "price": px,
                        "percent": pct_val,
                        "volume": vol_val,
                        "volume_source": volume_source,
                        "vwap": vw_val,
                        "vwap_source": vwap_source,
                        "ratio": r_val,
                        "ratio_source": ratio_source,
                        "turnover_pct": turnover_pct,
                        "open": op_val,
                        "high": high_val,
                        "low": low_val,
                        "trade": px,
                        "ts": ts_val,
                        "timestamp_source": timestamp_source,
                        "history_volume_ratio": None,
                        "source": quote_source,
                        "open_low_verified": open_low_verified,
                        "daily_open_low": self.get_daily_open_low_info(c6, day),
                    }
                    if row_trade_day:
                        quotes_map[c6]["trade_date"] = row_trade_day
                    selection = selection_evidence_map.get(c6)
                    if selection is not None:
                        quotes_map[c6]["selection_evidence"] = selection
                    if quote_source == "sina_observer_readonly" and math.isfinite(amt_val) and amt_val > 0:
                        quotes_map[c6]["amount"] = amt_val
                    if v_hist_ratio is not None:
                        history_ratio = _to_float_scalar(v_hist_ratio[i], float("nan"))
                        if math.isfinite(history_ratio) and history_ratio >= 0:
                            quotes_map[c6]["history_volume_ratio"] = history_ratio

                    # 健壮解析早期信号（全面兼容 float 1.0、bool True、字符串 "1" 等 Pandas 常见格式）
                    s_bot = _parse_signal_val(v_sig_bot[i]) if v_sig_bot is not None else 0
                    s_launch = _parse_signal_val(v_sig_launch[i]) if v_sig_launch is not None else 0
                    s_start = _parse_signal_val(v_sig_start[i]) if v_sig_start is not None else 0
                    s_base = _parse_signal_val(v_base[i]) if v_base is not None else 0

                    freshness_label = "same_day" if is_ts_fresh else ("missing_ts" if ts_val == 0.0 else "stale")

                    obs_evidence_map[c6] = {
                        "freshness": freshness_label,
                        "trade_date": row_trade_day or day,
                        "early_signals": {
                            "sig_bottom": {"value": s_bot},
                            "sig_launch": {"value": s_launch},
                            "sig_start": {"value": s_start},
                            "has_bottom_base": {"value": s_base},
                        },
                        "vwap": {
                            "timing": {"freshness": freshness_label},
                            "including_current": {},  # 由热榜合成动态10V，分时VWAP不能冒充10V
                        },
                    }
                except Exception:
                    row_errors += 1
                    continue

            if row_errors:
                logger.warning("[FusionShadow] 热榜快照逐股转换失败 %d/%d 条", row_errors, len(idx_list))

            if not quotes_map:
                return

            from ats.fusion.context import get_daily_context
            d_ctx = get_daily_context()
            # 市场涨幅中位数 (与实盘统一)
            from ats.fusion.hot_pool import quote_is_fresh
            fresh_pcts = [q["percent"] for q in quotes_map.values() if quote_is_fresh(q, now)]
            mkt_pct = float(np.median(fresh_pcts)) if len(fresh_pcts) >= self.hot_pool.config.min_valid_members else None
            with self.hot_pool._state_lock:
                self.hot_pool.market_evidence = {
                    "freshness": "same_day" if mkt_pct is not None else "unavailable",
                    "source": quote_source, "trade_date": day, "sample_count": len(fresh_pcts),
                    "market_pct": mkt_pct,
                }

                self.hot_pool.step_frame(
                    trade_date=day,
                    event_ts=now,
                    quotes_map=quotes_map,
                    daily_ctx_getter=lambda c, d: d_ctx.asof(c, d) if (d_ctx and d_ctx.ok) else {},
                    obs_evidence_map=obs_evidence_map,
                    market_pct=mkt_pct,
                    source=quote_source,
                )
                diagnostics = getattr(self.hot_pool, "frame_diagnostics", None)
                if isinstance(diagnostics, dict):
                    diagnostics["selection_evidence"] = dict(df_all_data.attrs.get("selection_diagnostics") or {})
                    diagnostics["real_flow_valid"] = sum((q.get("selection_evidence") or {}).get("funds_status") == "valid"
                                                         for q in quotes_map.values())
                    diagnostics["real_flow_sustained"] = sum((q.get("selection_evidence") or {}).get("sustained_inflow") is True
                                                             for q in quotes_map.values())
                    diagnostics["quote_contract"] = {
                        "volume_warmup_count": int(df_all_data.attrs.get("volume_warmup_count", 0)),
                        "volume_reference_days": list(df_all_data.attrs.get("volume_reference_days") or []),
                        "timestamp_columns": [name for name, _ in timestamp_columns],
                        "raw_timestamp_samples": {name: series.head(3).astype(str).tolist()
                                                  for name, series in timestamp_columns},
                        "timestamp_sources": dict(Counter(q["timestamp_source"] for q in quotes_map.values())),
                        "missing_timestamp": sum(q["ts"] <= 0 for q in quotes_map.values()),
                        "stale_timestamp": sum(0 < q["ts"] < now - 60 for q in quotes_map.values()),
                        "future_timestamp": sum(q["ts"] > now + 60 for q in quotes_map.values()),
                        "oldest_timestamp": min((q["ts"] for q in quotes_map.values() if q["ts"] > 0), default=None),
                        "newest_timestamp": max((q["ts"] for q in quotes_map.values() if q["ts"] > 0), default=None),
                        "volume_sources": dict(Counter(q.get("volume_source", "unavailable") for q in quotes_map.values())),
                        "ratio_sources": dict(Counter(q.get("ratio_source", "unavailable") for q in quotes_map.values())),
                        "missing_volume": sum(q["volume"] <= 0 for q in quotes_map.values()),
                        "missing_volume_ratio": sum(q.get("ratio_source") in
                            ("unavailable", "turnover_pct_unusable_for_volume_ratio") for q in quotes_map.values()),
                    }

                if "native_volume_samples" in df_all_data.attrs:
                    windows = {code: list(points) for code, points in df_all_data.attrs["native_volume_samples"].items()}
                    references = {}
                    for code, (times, quantities) in df_all_data.attrs.get("native_volume_references", {}).items():
                        end = int(np.searchsorted(times, now, side="right"))
                        if end:
                            references[code] = [times[max(0, end - 20):end].tolist(), quantities[max(0, end - 20):end].tolist()]
                    self.hot_pool.quote_volume_windows = windows
                    self.hot_pool.quote_volume_references = references

            # 3. 盘中按 60 秒窗口写 RAMDisk（非交易/收盘后仅做一次最终落盘，禁止周期性空写 SSD）。
            cur_valid_ts = float(getattr(self.hot_pool, "last_valid_ts", 0.0) or 0.0)
            if cur_valid_ts > 0.0:
                save_interval = getattr(self, "_hot_pool_save_interval", 60.0)
                if self._is_offhours_snapshot_ts(now):
                    if getattr(self, "_hot_pool_post_close_saved_day", "") != day:
                        self._hot_pool_post_close_saved_day = day
                        self._last_hot_pool_save_ts = now
                        from ats.fusion.hot_pool import save_hot_pool_state_async
                        save_hot_pool_state_async(self.hot_pool, self._log_dir)
                else:
                    if getattr(self, "_hot_pool_post_close_saved_day", "") == day:
                        self._hot_pool_post_close_saved_day = ""
                    if now - self._last_hot_pool_save_ts >= save_interval:
                        self._last_hot_pool_save_ts = now
                        from ats.fusion.hot_pool import save_hot_pool_state_async
                        save_hot_pool_state_async(self.hot_pool, self._log_dir)
        except Exception as exc:
            err_cnt = getattr(self, "_step_hot_pool_err_cnt", 0) + 1
            self._step_hot_pool_err_cnt = err_cnt
            if err_cnt <= 3 or err_cnt % 50 == 0:
                logger.warning("[FusionShadow] step_hot_pool exception (count=%d): %s", err_cnt, exc, exc_info=True)
            else:
                logger.debug("[FusionShadow] step_hot_pool exception (count=%d): %s", err_cnt, exc)
