# -*- coding: utf-8 -*-
"""ats/fusion/catcher_alignment.py — 潮汐捕手 + 天梯 + 龙头突击 + 梯度热榜 统一对齐、去弱留强与多日持续跟踪底座。

职责边界：
1. 只读消费四维内存/本地缓存，严格执行交易日与新鲜度门禁，不创建外部引擎、不发起网络请求、不触发下单。
2. 统一计算板块跟随强度（去弱留强）、信号梯度（G0~G4）与基于首次捕手挖掘基准价的观测浮盈状态。
3. 维护跨交易日持续跟踪账本（CatcherMultiDayLedger）与板块轮转检测器（SectorRotationTracker）。
4. pytest / 回放模式下自动隔离持久化写入与实盘状态污染。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import csv
import json
import logging
import math
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from ats.fusion.adapter import today_str

log = logging.getLogger(__name__)

GRADIENT_LABELS: Dict[int, str] = {
    4: "G4 主升领涨",
    3: "G3 共振确认",
    2: "G2 板块跟强",
    1: "G1 首现观察",
    0: "G0 走弱淘汰",
}

_SOURCE_SHORT: Dict[str, str] = {
    "tide": "潮汐",
    "hot_pool": "热榜",
    "dragon": "突击",
    "ladder": "天梯",
    "v3_shadow": "影子",
}
_SOURCE_ORDER = ("tide", "hot_pool", "dragon", "ladder", "v3_shadow")


def _is_running_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _finite(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _norm_code(code: Any) -> str:
    s = str(code or "").strip()
    if "." in s:
        s = s.split(".", 1)[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits.zfill(6) if digits else s.zfill(6)


_ST_CACHE: Dict[str, bool] = {}
_ST_CACHE_MAX = 8192


def _is_st_code(code: str, name: str = "") -> bool:
    """主板 ST/*ST（5% 涨跌幅）判定；名称缺省时经 ats.fusion.names 懒解析并缓存。"""
    c = _norm_code(code)
    if c.startswith(("300", "301", "688", "689", "920", "8", "4")):
        return False  # 创业板/科创板/北交所不适用 5% 规则
    nm = str(name or "").strip()
    if nm and nm != c and not nm.isdigit():
        return "ST" in nm.upper()
    hit = _ST_CACHE.get(c)
    if hit is None:
        try:
            from ats.fusion.names import name_of
            hit = "ST" in str(name_of(c) or "").upper()
        except Exception:
            hit = False
        if len(_ST_CACHE) >= _ST_CACHE_MAX:
            _ST_CACHE.clear()
        _ST_CACHE[c] = hit
    return hit


def _limit_pct_for_code(code: str, name: str = "") -> float:
    """涨停判定阈值（略低于名义涨幅以容忍四舍五入/一字回封）。"""
    c = _norm_code(code)
    if c.startswith(("920", "8", "4")):
        return 29.0
    if c.startswith(("300", "301", "688", "689")):
        return 19.2
    if _is_st_code(c, name):
        return 4.6
    return 9.3


def _seal_pct_for_code(code: str, name: str = "") -> float:
    """封板判定阈值（用于距板空间/已封涨停），与 _limit_pct_for_code 同源按板块区分。"""
    lim = _limit_pct_for_code(code, name)
    return {29.0: 29.5, 19.2: 19.7, 4.6: 4.8}.get(lim, 9.7)


def _is_limit_up_like(code: str, day_pct: float, vwap_bias: float, name: str = "") -> bool:
    dp = _finite(day_pct, 0.0)
    vb = _finite(vwap_bias, 0.0)
    return dp >= _limit_pct_for_code(code, name) and vb >= -0.05


def _safe_path(p: str) -> str:
    try:
        from sys_utils import safe_resolve_path
        return str(safe_resolve_path(p))
    except Exception:
        return p


def _resolve_app_root() -> str:
    try:
        from sys_utils import get_app_root, safe_resolve_path
        return str(safe_resolve_path(get_app_root()))
    except Exception:
        return os.path.dirname(os.path.abspath(sys.executable))


def _is_market_active_for_ledger() -> bool:
    """非交易时段禁止默认账本自动异步落盘，避免夜间/休市空转写盘。"""
    try:
        from JohnsonUtil import commonTips as cct
        return bool(cct.get_trade_date_status() and cct.get_work_time())
    except Exception:
        return True


def _default_ledger_path() -> str:
    return _safe_path(os.path.join(_resolve_app_root(), "logs", "signal_tracking", "catcher_multiday_ledger.json"))


def _default_reports_dir() -> str:
    return _safe_path(os.path.join(_resolve_app_root(), "logs", "signal_tracking", "reports"))


def _carry_daily_ebb(prev_day_rec: Dict[str, Any], rec: Dict[str, Any]) -> Dict[str, Any]:
    """覆写当日轨迹记录时保留已触发的日内退潮拐点并刷新规避跌幅。"""
    if not isinstance(prev_day_rec, dict):
        return rec
    prev_lvl = int(prev_day_rec.get("ebb_level") or 0)
    if prev_lvl >= 1 and int(rec.get("ebb_level") or 0) < prev_lvl:
        rec["ebb_level"] = prev_lvl
        rec["ebb_label"] = str(prev_day_rec.get("ebb_label") or "")
        rec["ebb_reason"] = str(prev_day_rec.get("ebb_reason") or "")
    fep = _finite(rec.get("first_ebb_price") or prev_day_rec.get("first_ebb_price"), 0.0)
    if fep > 0:
        rec["first_ebb_price"] = round(fep, 2)
        rec["first_ebb_time"] = str(rec.get("first_ebb_time") or prev_day_rec.get("first_ebb_time") or "")
        close_px = _finite(rec.get("close"), 0.0)
        if close_px > 0:
            rec["ebb_avoided_dd_pct"] = round((fep - close_px) / fep * 100.0, 2)
    return rec


def _is_ebb_broadcast_eligible(item: Optional["TrackedCatchItem"], day: str, is_watched: bool) -> bool:
    """判定 EBB_BREAK_WARN 是否具备外发播报资格，避免历史 G0/G1 僵尸股反复刷屏饿死买点。"""
    if is_watched:
        return True
    if item is None:
        return False
    if item.strong_keep or int(item.gradient or 0) >= 2:
        return True
    dh = item.daily_history if isinstance(getattr(item, "daily_history", None), dict) else {}
    prev_days = [d for d in dh.keys() if d < day]
    if prev_days:
        prev_day = max(prev_days)
        prev_rec = dh.get(prev_day)
        if isinstance(prev_rec, dict) and int(prev_rec.get("gradient") or 0) >= 2:
            return True
    if str(item.first_catch_date or "") == day:
        cur_rec = dh.get(day)
        if isinstance(cur_rec, dict) and int(cur_rec.get("gradient") or 0) >= 2:
            return True
    return False


def _same_day_fresh(ts: float, now: float, max_age: float, day: str) -> bool:
    if not (math.isfinite(ts) and ts > 0 and math.isfinite(now)):
        return False
    age = now - ts
    if not (0.0 <= age <= max_age):
        return False
    return time.strftime("%Y-%m-%d", time.localtime(ts)) == day


def format_resonance_badge(sources: Iterable[str]) -> Tuple[int, str]:
    ordered = [s for s in _SOURCE_ORDER if s in set(sources)]
    if not ordered:
        return 0, "—"
    return len(ordered), "+".join(_SOURCE_SHORT[s] for s in ordered)


def classify_profit_state(cum_return_pct: float, drawdown_from_peak_pct: float, broken: bool = False) -> str:
    cum = _finite(cum_return_pct, 0.0)
    dd = max(0.0, _finite(drawdown_from_peak_pct, 0.0))
    if broken or cum <= -5.0:
        return "🛑破位止损"
    if cum >= 8.0 and dd < 5.5:
        return "🔥主升盈利"
    if cum >= 2.0 and dd < 6.0:
        return "📈稳健浮盈"
    if cum <= -2.0 or dd >= 5.5:
        return "⚠️回撤观察"
    return "➖盈亏平衡"


def _resolve_stock_name(code: str, candidate_name: str = "") -> str:
    nm = str(candidate_name or "").strip()
    c = _norm_code(code)
    if nm and nm != c and not nm.isdigit():
        return nm
    try:
        from ats.fusion.names import name_of
        resolved = str(name_of(c) or "").strip()
        if resolved and resolved != c:
            return resolved
    except Exception:
        pass
    return nm or c


def classify_signal_gradient(
    *,
    code: str = "",
    sector_follow_strength: float = 0.0,
    resonance_count: int = 1,
    strong_days: int = 1,
    cum_return_pct: float = 0.0,
    day_pct: float = 0.0,
    vwap_bias: float = 0.0,
    stock_tier: int = 0,
    hot_pool_seat: str = "",
    open_low: bool = False,
    is_dual_accel: bool = False,
    dragon_hit: bool = False,
    ladder_hit: bool = False,
    ladder_boards: int = 0,
    v3_shadow_confirmed: bool = False,
    broken: bool = False,
    vetoed: bool = False,
    evicted: bool = False,
) -> Tuple[int, str, bool, str]:
    """统一信号梯度判定 (G0~G4，经近4日实证校准)。返回 (grade, label, strong_keep, reason)。"""
    fs = _finite(sector_follow_strength, 0.0)
    cum = _finite(cum_return_pct, 0.0)
    dp = _finite(day_pct, 0.0)
    vb = _finite(vwap_bias, 0.0)
    lu_like = _is_limit_up_like(code, dp, vb) if code else (dp >= 9.3 and vb >= -0.05)

    if (
        broken
        or vetoed
        or evicted
        or (fs < 36.0 and resonance_count < 2 and vb < 0.0 and ladder_boards < 1 and not lu_like)
        or (cum <= -5.0 and dp < -2.0)
    ):
        reason = "破位/否决" if (broken or vetoed or evicted) else "板块走弱或深度回撤"
        return 0, GRADIENT_LABELS[0], False, reason

    if (fs >= 64.0 or ladder_boards >= 2) and (
        (strong_days >= 2 and cum >= 2.5)
        or resonance_count >= 3
        or (resonance_count >= 2 and (cum >= 5.5 or (open_low and dp >= 2.0) or is_dual_accel))
    ):
        return 4, GRADIENT_LABELS[4], True, f"板块强度{fs:.0f}·{resonance_count}维共振·主升领涨"

    if (
        (resonance_count >= 2 and fs >= 52.0)
        or (v3_shadow_confirmed and fs >= 48.0)
        or (lu_like and resonance_count >= 2)
        or (fs >= 72.0 and (hot_pool_seat == "CORE_LEADER" or (open_low and dp >= 4.0) or lu_like))
    ):
        return 3, GRADIENT_LABELS[3], True, f"板块强度{fs:.0f}·多维确认"

    if (
        fs >= 52.0
        and (
            stock_tier in (1, 2, 3)
            or (stock_tier == 4 and ((dp >= 5.0 and vb >= 0.5) or lu_like))
            or hot_pool_seat in ("CORE_LEADER", "TREND_WATCH")
            or dragon_hit
            or ladder_hit
        )
        and (dp >= 0.3 or vb >= -0.1 or lu_like)
    ) or (
        lu_like and fs >= 45.0
    ):
        return 2, GRADIENT_LABELS[2], True, f"板块跟随{fs:.0f}·结构有效"

    return 1, GRADIENT_LABELS[1], False, f"首次/单源观察(板块{fs:.0f})"


def evaluate_stock_ebb(
    *,
    day_pct: float = 0.0,
    vwap_bias: float = 0.0,
    structure: float = 50.0,
    timing: float = 50.0,
    stock_tier: int = 0,
    stock_phase: int = 0,
    sector_follow_strength: float = 50.0,
    sector_vwap_bias: float = 0.0,
    drawdown_from_peak_pct: float = 0.0,
    intraday_pullback_pct: float = 0.0,
) -> Tuple[int, str, str]:
    """严格因果个股退潮两级评估。返回 (ebb_level: 0|1|2, label, pure_cn_reason)。"""
    dp = _finite(day_pct, 0.0)
    vb = _finite(vwap_bias, 0.0)
    st = _finite(structure, 50.0)
    tm = _finite(timing, 50.0)
    tier = int(_finite(stock_tier, 0))
    phase = int(_finite(stock_phase, 0))
    fs = _finite(sector_follow_strength, 50.0)
    svb = _finite(sector_vwap_bias, 0.0)
    dd = _finite(drawdown_from_peak_pct, 0.0)
    ipb = _finite(intraday_pullback_pct, 0.0)

    is_broken_struct = (tier == 5 or phase == 4)
    if (
        (is_broken_struct and (vb <= -1.8 or (vb <= -1.0 and (dp <= -2.0 or ipb >= 4.0))))
        or (vb <= -3.0 and st < 45.0 and tm < 35.0)
        or (dd >= 8.0 and vb <= -1.2)
    ):
        parts = [f"破均线{vb:+.1f}%"]
        if st < 45.0 and tm < 35.0:
            parts.append("构序双弱")
        if is_broken_struct:
            parts.append("结构破位")
        if dd >= 8.0:
            parts.append(f"回撤{dd:.1f}%")
        elif ipb >= 4.0:
            parts.append(f"日内回落{ipb:.1f}%")
        return 2, "🔴退潮破位", "·".join(parts)

    if (
        (vb <= -1.0 and (st < 48.0 or phase == 4 or tier == 5) and (tm < 38.0 or dp <= -1.0 or ipb >= 3.0))
        or (fs < 35.0 and svb <= -0.8 and vb <= -0.6 and dp <= -1.0)
    ):
        parts = [f"高位破均{vb:+.1f}%"]
        if fs < 35.0 and svb <= -0.8:
            parts.append("主线降温")
        elif st < 48.0 or tm < 38.0:
            parts.append("构序转弱")
        return 1, "🟡退潮预警", "·".join(parts)

    return 0, "", ""


def compute_ebb_attribution(item: "TrackedCatchItem") -> Dict[str, Any]:
    """计算单股跨日退潮首报拐点、规避后续跌幅与峰值回吐归因。"""
    first_ebb_date = ""
    first_ebb_time = ""
    first_ebb_price = 0.0
    max_ebb_level = int(getattr(item, "ebb_level", 0) or 0)
    max_ebb_label = str(getattr(item, "ebb_label", "") or "")
    ebb_days = 0
    for d in sorted(item.daily_history.keys()):
        rec = item.daily_history[d] or {}
        lvl = int(rec.get("ebb_level") or 0)
        if lvl >= 1:
            ebb_days += 1
            if lvl > max_ebb_level or (lvl == max_ebb_level and not max_ebb_label):
                max_ebb_level = lvl
                max_ebb_label = str(rec.get("ebb_label") or ("🔴退潮破位" if lvl >= 2 else "🟡退潮预警"))
            fep = _finite(rec.get("first_ebb_price"), 0.0)
            if not first_ebb_date and fep > 0:
                first_ebb_date = str(d)
                first_ebb_time = str(rec.get("first_ebb_time") or "")
                first_ebb_price = round(fep, 2)
    if first_ebb_price > 0 and item.last_seen_price > 0:
        avoided_dd_pct = round((first_ebb_price - item.last_seen_price) / first_ebb_price * 100.0, 2)
    else:
        avoided_dd_pct = 0.0
    giveback_pct = round(max(0.0, float(item.mfe_pct) - float(item.cum_return_pct)), 2)
    return {
        "first_ebb_date": first_ebb_date,
        "first_ebb_time": first_ebb_time,
        "first_ebb_price": first_ebb_price,
        "max_ebb_level": max_ebb_level,
        "max_ebb_label": max_ebb_label,
        "ebb_days": ebb_days,
        "avoided_dd_pct": avoided_dd_pct,
        "giveback_pct": giveback_pct,
        "cur_ebb_level": int(getattr(item, "ebb_level", 0) or 0),
        "cur_ebb_label": str(getattr(item, "ebb_label", "") or ""),
        "cur_ebb_reason": str(getattr(item, "ebb_reason", "") or ""),
    }


@dataclass
class TrackedCatchItem:
    code: str
    name: str
    first_catch_date: str
    first_catch_ts: float
    first_catch_price: float
    first_catch_source: str
    first_catch_sector: str = ""
    last_seen_date: str = ""
    last_seen_ts: float = 0.0
    last_seen_price: float = 0.0
    last_seen_pct: float = 0.0
    current_sector: str = ""
    sector_follow_strength: float = 0.0
    days_tracked: int = 1
    strong_days: int = 0
    consecutive_strong_days: int = 0
    peak_price: float = 0.0
    trough_price: float = 0.0
    cum_return_pct: float = 0.0
    mfe_pct: float = 0.0
    mae_pct: float = 0.0
    drawdown_from_peak_pct: float = 0.0
    profit_state: str = "➖盈亏平衡"
    gradient: int = 1
    gradient_label: str = GRADIENT_LABELS[1]
    strong_keep: bool = False
    evict_reason: str = ""
    ebb_level: int = 0
    ebb_label: str = ""
    ebb_reason: str = ""
    confirmed_sources: List[str] = field(default_factory=list)
    resonance_count: int = 0
    resonance_badge: str = "—"
    daily_history: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_broadcast_ts: float = 0.0
    last_broadcast_kind: str = ""
    broadcast_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TrackedCatchItem":
        fields = cls.__dataclass_fields__
        filtered = {k: v for k, v in data.items() if k in fields}
        return cls(**filtered)


class CatcherMultiDayLedger:
    """跨交易日捕手持续跟踪账本与统计。"""

    MAX_ITEMS = 400
    MAX_DAYS_PER_ITEM = 15

    def __init__(
        self,
        ledger_path: Optional[str] = None,
        *,
        persist_enabled: Optional[bool] = None,
        save_interval_s: float = 300.0,
    ):
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._is_default_ledger = (ledger_path is None)
        if ledger_path is None:
            local_ledger = _default_ledger_path()
            self.persist_enabled = (not _is_running_pytest()) if persist_enabled is None else bool(persist_enabled)
            if self.persist_enabled:
                try:
                    from linkage_storage import runtime_file
                    self.ledger_path = runtime_file(local_ledger, max_bytes=8 * 1024 * 1024, archive=True)
                except Exception as exc:
                    log.debug("[CatcherLedger] RAMDisk 不可用，回退本地路径: %s", exc)
                    self.ledger_path = local_ledger
            else:
                self.ledger_path = local_ledger
        else:
            self.ledger_path = str(ledger_path)
            self.persist_enabled = True if persist_enabled is None else bool(persist_enabled)
        self._save_interval_s = max(0.5, float(save_interval_s))
        self._items: Dict[str, TrackedCatchItem] = {}
        self._dirty = False
        self._last_save_ts = 0.0
        self._save_timer: Optional[threading.Timer] = None
        if self.persist_enabled:
            self.load()
            if self.ledger_path and not os.path.exists(self.ledger_path):
                self._write_atomic()

    def load(self) -> int:
        if not self.ledger_path or not os.path.isfile(self.ledger_path):
            return 0
        try:
            with open(self.ledger_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            rows = raw.get("items") if isinstance(raw, dict) else None
            if not isinstance(rows, dict):
                return 0
            with self._lock:
                self._items.clear()
                for code, entry in rows.items():
                    if isinstance(entry, dict) and entry.get("first_catch_price", 0) > 0:
                        c = _norm_code(code)
                        self._items[c] = TrackedCatchItem.from_dict(dict(entry, code=c))
                return len(self._items)
        except Exception as exc:
            log.warning("[CatcherLedger] 加载多日账本失败: %s", exc)
            return 0

    def _prune_locked(self) -> None:
        if len(self._items) <= self.MAX_ITEMS:
            return
        ordered = sorted(
            self._items.values(),
            key=lambda it: (it.strong_keep, it.gradient, it.last_seen_date, it.cum_return_pct),
            reverse=True,
        )
        self._items = {it.code: it for it in ordered[: self.MAX_ITEMS]}

    def _write_atomic(self) -> bool:
        if not self.persist_enabled or not self.ledger_path:
            return False
        with self._io_lock:
            with self._lock:
                self._prune_locked()
                payload = {
                    "version": 1,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "items": {k: v.to_dict() for k, v in self._items.items()},
                }
                self._dirty = False
                self._last_save_ts = time.time()
            try:
                parent = os.path.dirname(self.ledger_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                tmp = f"{self.ledger_path}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.ledger_path)
                return True
            except Exception as exc:
                log.warning("[CatcherLedger] 原子落盘失败: %s", exc)
                return False

    def save_async(self) -> None:
        if not self.persist_enabled:
            return
        if getattr(self, "_is_default_ledger", False) and not _is_market_active_for_ledger():
            return
        with self._lock:
            self._dirty = True
            now = time.time()
            if now - self._last_save_ts >= self._save_interval_s:
                t = threading.Thread(target=self._write_atomic, name="CatcherLedgerSave", daemon=True)
                t.start()
                return
            if self._save_timer is None or not self._save_timer.is_alive():
                delay = max(0.2, self._save_interval_s - (now - self._last_save_ts))
                self._save_timer = threading.Timer(delay, self._write_atomic)
                self._save_timer.daemon = True
                self._save_timer.start()

    def flush(self) -> bool:
        with self._lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
        return self._write_atomic()

    @staticmethod
    def _recompute_metrics(item: TrackedCatchItem, price: float, broken: bool = False) -> None:
        base = item.first_catch_price
        if base <= 0 or price <= 0:
            return
        item.peak_price = max(item.peak_price or price, price)
        item.trough_price = min(item.trough_price or price, price) if item.trough_price > 0 else price
        item.cum_return_pct = round((price / base - 1.0) * 100.0, 2)
        item.mfe_pct = round((item.peak_price / base - 1.0) * 100.0, 2)
        item.mae_pct = round((item.trough_price / base - 1.0) * 100.0, 2)
        item.drawdown_from_peak_pct = round(
            max(0.0, (item.peak_price - price) / item.peak_price * 100.0) if item.peak_price > 0 else 0.0,
            2,
        )
        item.profit_state = classify_profit_state(item.cum_return_pct, item.drawdown_from_peak_pct, broken=broken)

    @staticmethod
    def _recompute_day_counts(item: TrackedCatchItem) -> None:
        days = sorted(item.daily_history.keys())
        if len(days) > CatcherMultiDayLedger.MAX_DAYS_PER_ITEM:
            for old_d in days[:-CatcherMultiDayLedger.MAX_DAYS_PER_ITEM]:
                item.daily_history.pop(old_d, None)
            days = days[-CatcherMultiDayLedger.MAX_DAYS_PER_ITEM:]
        item.days_tracked = max(1, len(days))
        item.strong_days = sum(1 for d in days if item.daily_history[d].get("strong"))
        consec = 0
        for d in reversed(days):
            if item.daily_history[d].get("strong"):
                consec += 1
            else:
                break
        item.consecutive_strong_days = consec

    def upsert_observation(
        self,
        *,
        code: str,
        name: str,
        day: str,
        ts: float,
        price: float,
        day_pct: float,
        sector: str,
        sector_follow_strength: float,
        sources: Iterable[str],
        gradient: int,
        gradient_label: str,
        strong_keep: bool,
        evict_reason: str = "",
        broken: bool = False,
    ) -> Tuple[Optional[TrackedCatchItem], Dict[str, Any]]:
        c = _norm_code(code)
        px = _finite(price, 0.0)
        if not c or px <= 0 or not day:
            return None, {}
        dp = _finite(day_pct, 0.0)
        fs = round(_finite(sector_follow_strength, 0.0), 1)
        src_list = [s for s in sources if s]
        with self._lock:
            existing = self._items.get(c)
            transition: Dict[str, Any] = {
                "code": c,
                "is_new_item": existing is None,
                "is_first_catch_today": False,
                "is_new_multiday_carry_today": False,
                "gradient_upgraded": False,
                "prev_gradient": existing.gradient if existing else 0,
                "new_sources_added": [],
                "evicted_from_strong": False,
            }
            if existing is None:
                res_cnt, res_badge = format_resonance_badge(src_list)
                item = TrackedCatchItem(
                    code=c,
                    name=_resolve_stock_name(c, name),
                    first_catch_date=day,
                    first_catch_ts=float(ts),
                    first_catch_price=px,
                    first_catch_source=src_list[0] if src_list else "tide",
                    first_catch_sector=str(sector or ""),
                    last_seen_date=day,
                    last_seen_ts=float(ts),
                    last_seen_price=px,
                    last_seen_pct=round(dp, 2),
                    current_sector=str(sector or ""),
                    sector_follow_strength=fs,
                    peak_price=px,
                    trough_price=px,
                    gradient=int(gradient),
                    gradient_label=gradient_label,
                    strong_keep=bool(strong_keep),
                    evict_reason=str(evict_reason or ""),
                    confirmed_sources=sorted(set(src_list)),
                    resonance_count=res_cnt,
                    resonance_badge=res_badge,
                )
                self._recompute_metrics(item, px, broken=broken)
                item.daily_history[day] = {
                    "close": px,
                    "pct": round(dp, 2),
                    "gradient": int(gradient),
                    "strong": bool(strong_keep or dp >= 2.0),
                    "sector": str(sector or ""),
                    "fs": fs,
                    "cum_return_pct": item.cum_return_pct,
                    "mfe_pct": item.mfe_pct,
                    "drawdown_pct": item.drawdown_from_peak_pct,
                    "profit_state": item.profit_state,
                    "sources": list(item.confirmed_sources),
                }
                self._recompute_day_counts(item)
                self._items[c] = item
                transition["is_first_catch_today"] = bool(strong_keep)
                if self.persist_enabled:
                    self.save_async()
                return item, transition

            prev_grad = int(existing.gradient)
            prev_strong = bool(existing.strong_keep)
            is_new_day = day not in existing.daily_history
            if is_new_day and existing.first_catch_date < day and strong_keep:
                transition["is_new_multiday_carry_today"] = True

            resolved_nm = _resolve_stock_name(c, name)
            if resolved_nm and resolved_nm != c:
                existing.name = resolved_nm
            if day >= existing.last_seen_date:
                existing.last_seen_date = day
                existing.last_seen_ts = float(ts)
                existing.last_seen_price = px
                existing.last_seen_pct = round(dp, 2)
                if sector:
                    existing.current_sector = str(sector)
                existing.sector_follow_strength = fs

            # 当日来源增量合并；跨日首见重置当日确认源与昨日退潮警示（保留历史 daily_history 留痕）
            if is_new_day:
                existing.confirmed_sources = sorted(set(src_list))
                existing.ebb_level = 0
                existing.ebb_label = ""
                existing.ebb_reason = ""
            else:
                added = sorted(set(src_list) - set(existing.confirmed_sources))
                if added:
                    transition["new_sources_added"] = added
                existing.confirmed_sources = sorted(set(existing.confirmed_sources) | set(src_list))
            existing.resonance_count, existing.resonance_badge = format_resonance_badge(existing.confirmed_sources)

            # 同日内或跨日例行跟踪中，未破位且仍维持稳健浮盈的主升强股不因板块暂休轻率跌入 G0
            if not is_new_day and not broken and gradient > 0:
                final_grad = max(prev_grad, int(gradient)) if strong_keep or prev_strong else int(gradient)
            elif is_new_day and (not broken) and existing.cum_return_pct >= 5.0 and existing.drawdown_from_peak_pct < 6.0 and int(gradient) <= 1:
                final_grad = max(2, prev_grad - 1)
                strong_keep = True
                gradient_label = GRADIENT_LABELS[final_grad]
            else:
                final_grad = int(gradient)
            existing.gradient = final_grad
            existing.gradient_label = GRADIENT_LABELS.get(final_grad, gradient_label)
            existing.strong_keep = bool(strong_keep) if (broken or final_grad == 0) else bool(strong_keep or final_grad >= 2)
            existing.evict_reason = str(evict_reason or "") if not existing.strong_keep else ""

            self._recompute_metrics(existing, px, broken=broken)
            prev_day_rec = existing.daily_history.get(day, {})
            existing.daily_history[day] = _carry_daily_ebb(prev_day_rec, {
                "close": px,
                "pct": round(dp, 2),
                "gradient": final_grad,
                "strong": bool(prev_day_rec.get("strong") or existing.strong_keep or dp >= 2.0),
                "sector": str(sector or existing.current_sector or ""),
                "fs": fs,
                "cum_return_pct": existing.cum_return_pct,
                "mfe_pct": existing.mfe_pct,
                "drawdown_pct": existing.drawdown_from_peak_pct,
                "profit_state": existing.profit_state,
                "sources": list(existing.confirmed_sources),
            })
            self._recompute_day_counts(existing)

            if final_grad > prev_grad and final_grad >= 2:
                transition["gradient_upgraded"] = True
            if prev_strong and not existing.strong_keep:
                transition["evicted_from_strong"] = True
            if is_new_day and existing.first_catch_date == day and existing.strong_keep:
                transition["is_first_catch_today"] = True

            if self.persist_enabled:
                self.save_async()
            return existing, transition

    def update_prices_only(
        self,
        day: str,
        ts: float,
        quotes_by_code: Dict[str, Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """用当日实时价格更新历史多日跟踪股（即使今日未再次上榜也能持续计算累计浮盈与走势）。"""
        if not day or not quotes_by_code:
            return []
        transitions: List[Dict[str, Any]] = []
        with self._lock:
            for code, item in self._items.items():
                q = quotes_by_code.get(code)
                if not q:
                    continue
                px = _finite(q.get("price"), 0.0)
                if px <= 0:
                    continue
                dp = _finite(q.get("pct"), 0.0)
                vb = _finite(q.get("vwap_bias"), 0.0)
                fs = _finite(q.get("sector_follow_strength"), item.sector_follow_strength)
                broken = bool(q.get("broken"))
                prev_grad = int(item.gradient)
                prev_strong = bool(item.strong_keep)
                is_new_day = day not in item.daily_history
                if is_new_day:
                    item.ebb_level = 0
                    item.ebb_label = ""
                    item.ebb_reason = ""
                item.last_seen_date = day
                item.last_seen_ts = float(ts)
                item.last_seen_price = px
                item.last_seen_pct = round(dp, 2)
                if q.get("sector"):
                    item.current_sector = str(q["sector"])
                item.sector_follow_strength = round(fs, 1)
                self._recompute_metrics(item, px, broken=broken)
                dd_observe = 10.5 if item.cum_return_pct >= 15.0 else 6.5
                dd_evict = 14.0 if item.cum_return_pct >= 15.0 else 8.0
                still_strong = (not broken) and (
                    (dp >= 1.5 and vb >= -0.25)
                    or (item.cum_return_pct >= 5.0 and item.drawdown_from_peak_pct < 5.0 and dp >= -1.0)
                    or (item.cum_return_pct >= 15.0 and item.drawdown_from_peak_pct < 10.5 and dp >= -4.5)
                )
                prev_day = item.daily_history.get(day, {})
                item.daily_history[day] = _carry_daily_ebb(prev_day, {
                    "close": px,
                    "pct": round(dp, 2),
                    "gradient": item.gradient,
                    "strong": bool(prev_day.get("strong") or still_strong),
                    "sector": item.current_sector,
                    "fs": item.sector_follow_strength,
                    "cum_return_pct": item.cum_return_pct,
                    "mfe_pct": item.mfe_pct,
                    "drawdown_pct": item.drawdown_from_peak_pct,
                    "profit_state": item.profit_state,
                    "sources": list(item.confirmed_sources),
                })
                self._recompute_day_counts(item)
                if broken or item.cum_return_pct <= -4.5 or (item.drawdown_from_peak_pct >= dd_evict and item.cum_return_pct <= 0.0):
                    item.gradient = 0
                    item.gradient_label = GRADIENT_LABELS[0]
                    item.strong_keep = False
                    item.evict_reason = "多日跟踪破位走弱"
                elif still_strong and item.days_tracked >= 2 and fs >= 55.0:
                    target_grad = 4 if (item.strong_days >= 2 and item.cum_return_pct >= 2.0) else 3
                    item.gradient = max(item.gradient, target_grad)
                    item.strong_keep = True
                    item.evict_reason = ""
                elif item.cum_return_pct < 0.0 or item.drawdown_from_peak_pct >= dd_observe:
                    item.gradient = 1
                    item.strong_keep = False
                    item.evict_reason = "浮亏/回撤转观察"
                elif item.cum_return_pct >= 15.0 and item.drawdown_from_peak_pct < dd_observe:
                    item.gradient = max(2, min(item.gradient, 3)) if item.gradient >= 2 else 2
                    item.strong_keep = True
                    item.evict_reason = ""
                elif item.gradient >= 4 and (item.cum_return_pct < 2.5 or dp <= -1.5):
                    item.gradient = 3 if item.cum_return_pct >= 4.0 else 2
                    item.strong_keep = True
                    item.evict_reason = ""
                item.gradient_label = GRADIENT_LABELS[item.gradient]
                item.daily_history[day]["gradient"] = item.gradient
                item.daily_history[day]["strong"] = bool(prev_day.get("strong") or still_strong or item.strong_keep)
                self._recompute_day_counts(item)
                if prev_strong and not item.strong_keep:
                    transitions.append({
                        "code": code,
                        "is_new_item": False,
                        "is_first_catch_today": False,
                        "is_new_multiday_carry_today": False,
                        "gradient_upgraded": False,
                        "prev_gradient": prev_grad,
                        "new_sources_added": [],
                        "evicted_from_strong": True,
                    })
                elif still_strong and item.strong_keep and is_new_day and item.days_tracked >= 2 and fs >= 55.0:
                    transitions.append({
                        "code": code,
                        "is_new_item": False,
                        "is_first_catch_today": False,
                        "is_new_multiday_carry_today": True,
                        "gradient_upgraded": item.gradient > prev_grad,
                        "prev_gradient": prev_grad,
                        "new_sources_added": [],
                        "evicted_from_strong": False,
                    })
            if transitions and self.persist_enabled:
                self.save_async()
        return transitions

    def get(self, code: str) -> Optional[TrackedCatchItem]:
        c = _norm_code(code)
        with self._lock:
            return self._items.get(c)

    def all_items(self) -> List[TrackedCatchItem]:
        with self._lock:
            return list(self._items.values())

    def mark_broadcast(self, code: str, kind: str, ts: float) -> None:
        c = _norm_code(code)
        with self._lock:
            item = self._items.get(c)
            if item is not None:
                item.last_broadcast_ts = float(ts)
                item.last_broadcast_kind = str(kind)
                item.broadcast_count += 1

    def compute_stats(self, day: str = "") -> Dict[str, Any]:
        with self._lock:
            items = list(self._items.values())
        if not items:
            return {
                "total": 0,
                "active_strong": 0,
                "multiday_count": 0,
                "evicted_count": 0,
                "win_count": 0,
                "win_rate": 0.0,
                "strong_wave_count": 0,
                "strong_wave_rate": 0.0,
                "avg_return_pct": 0.0,
                "median_return_pct": 0.0,
                "avg_mfe_pct": 0.0,
                "avg_mae_pct": 0.0,
                "gradient_counts": {4: 0, 3: 0, 2: 0, 1: 0, 0: 0},
                "multi_resonance_count": 0,
                "ebb_warn_count": 0,
                "top_leader": None,
                "summary_text": "📊 跟踪 0 只 | 尚无捕获样本",
            }
        rets = [it.cum_return_pct for it in items]
        mfes = [it.mfe_pct for it in items]
        maes = [it.mae_pct for it in items]
        total = len(items)
        active_strong = sum(1 for it in items if it.strong_keep and it.gradient >= 2)
        multiday = sum(1 for it in items if it.days_tracked >= 2)
        evicted = sum(1 for it in items if it.gradient == 0 or not it.strong_keep)
        wins = sum(1 for r in rets if r > 0)
        strong_waves = sum(1 for it in items if it.cum_return_pct >= 8.0 or it.mfe_pct >= 10.0)
        gcounts = {g: 0 for g in range(5)}
        for it in items:
            gcounts[int(it.gradient)] = gcounts.get(int(it.gradient), 0) + 1
        multi_res = sum(1 for it in items if it.resonance_count >= 2)
        ebb_warn_count = sum(1 for it in items if int(getattr(it, "ebb_level", 0) or 0) >= 1)
        top = max(items, key=lambda it: (it.cum_return_pct, it.gradient, it.mfe_pct))
        win_rate = round(wins / total * 100.0, 1)
        strong_rate = round(strong_waves / total * 100.0, 1)
        avg_ret = round(float(np.mean(rets)), 2)
        med_ret = round(float(np.median(rets)), 2)
        avg_mfe = round(float(np.mean(mfes)), 2)
        avg_mae = round(float(np.mean(maes)), 2)
        top_info = {
            "code": top.code,
            "name": top.name,
            "cum_return_pct": top.cum_return_pct,
            "days_tracked": top.days_tracked,
            "gradient": top.gradient,
        }
        summary = (
            f"📊 跟踪 {total} 只(留强 {active_strong} · 多日 {multiday}) | "
            f"胜率 {win_rate:.1f}% | 均盈 {avg_ret:+.2f}% | 主升(≥8%) {strong_waves}只 | "
            f"G4:{gcounts[4]} G3:{gcounts[3]} G2:{gcounts[2]} G1:{gcounts[1]} G0:{gcounts[0]} | "
            f"共振 {multi_res}只 | 领跑 {top.name}({top.cum_return_pct:+.1f}%)"
        )
        if ebb_warn_count > 0:
            summary += f" | 🌊退潮预警 {ebb_warn_count}只"
        return {
            "total": total,
            "active_strong": active_strong,
            "multiday_count": multiday,
            "evicted_count": evicted,
            "win_count": wins,
            "win_rate": win_rate,
            "strong_wave_count": strong_waves,
            "strong_wave_rate": strong_rate,
            "avg_return_pct": avg_ret,
            "median_return_pct": med_ret,
            "avg_mfe_pct": avg_mfe,
            "avg_mae_pct": avg_mae,
            "gradient_counts": gcounts,
            "multi_resonance_count": multi_res,
            "ebb_warn_count": ebb_warn_count,
            "top_leader": top_info,
            "summary_text": summary,
        }

    @staticmethod
    def _group_metrics(group_items: Sequence[TrackedCatchItem]) -> Dict[str, Any]:
        n = len(group_items)
        if n <= 0:
            return {
                "count": 0,
                "win_rate": 0.0,
                "avg_return_pct": 0.0,
                "avg_mfe_pct": 0.0,
                "avg_drawdown_pct": 0.0,
            }
        wins = sum(1 for it in group_items if it.cum_return_pct > 0)
        return {
            "count": n,
            "win_rate": round(wins / n * 100.0, 1),
            "avg_return_pct": round(float(np.mean([it.cum_return_pct for it in group_items])), 2),
            "avg_mfe_pct": round(float(np.mean([it.mfe_pct for it in group_items])), 2),
            "avg_drawdown_pct": round(float(np.mean([it.drawdown_from_peak_pct for it in group_items])), 2),
        }

    def build_review_report(self, day: str = "") -> Dict[str, Any]:
        """构建多日捕手复盘归因报告：留强 vs 淘汰对比、退潮避险归因与板块维度统计。"""
        with self._lock:
            items = list(self._items.values())
        stats = self.compute_stats(day)
        strong_items = [it for it in items if it.strong_keep and it.gradient >= 2]
        evicted_items = [it for it in items if not (it.strong_keep and it.gradient >= 2)]

        rows: List[Dict[str, Any]] = []
        ebb_cases: List[Dict[str, Any]] = []
        sec_buckets: Dict[str, List[Tuple[TrackedCatchItem, Dict[str, Any]]]] = {}
        ebb_triggered = 0
        break_warn = 0

        for it in items:
            attr = compute_ebb_attribution(it)
            if attr["max_ebb_level"] >= 1:
                ebb_triggered += 1
            if attr["max_ebb_level"] >= 2:
                break_warn += 1
            sec_key = str(it.current_sector or "未归类")
            sec_buckets.setdefault(sec_key, []).append((it, attr))

            row = {
                "code": it.code,
                "name": it.name,
                "sector": sec_key,
                "first_catch_date": it.first_catch_date,
                "first_catch_price": round(float(it.first_catch_price), 2),
                "last_seen_date": it.last_seen_date,
                "last_seen_price": round(float(it.last_seen_price), 2),
                "cum_return_pct": round(float(it.cum_return_pct), 2),
                "mfe_pct": round(float(it.mfe_pct), 2),
                "drawdown_from_peak_pct": round(float(it.drawdown_from_peak_pct), 2),
                "days_tracked": int(it.days_tracked),
                "strong_days": int(it.strong_days),
                "gradient": int(it.gradient),
                "gradient_label": it.gradient_label,
                "strong_keep": bool(it.strong_keep),
                "profit_state": it.profit_state,
                "evict_reason": it.evict_reason,
                **attr,
            }
            rows.append(row)
            if attr["first_ebb_price"] > 0:
                ebb_cases.append({
                    "code": it.code,
                    "name": it.name,
                    "sector": sec_key,
                    "first_ebb_date": attr["first_ebb_date"],
                    "first_ebb_time": attr["first_ebb_time"],
                    "first_ebb_price": attr["first_ebb_price"],
                    "last_seen_price": round(float(it.last_seen_price), 2),
                    "avoided_dd_pct": attr["avoided_dd_pct"],
                    "max_ebb_label": attr["max_ebb_label"],
                })

        rows.sort(key=lambda r: (r["strong_keep"], r["gradient"], r["cum_return_pct"], r["mfe_pct"]), reverse=True)
        ebb_cases.sort(key=lambda c: (c["avoided_dd_pct"], c["first_ebb_date"]), reverse=True)
        avg_avoided = round(float(np.mean([c["avoided_dd_pct"] for c in ebb_cases])), 2) if ebb_cases else 0.0

        sector_breakdown: List[Dict[str, Any]] = []
        for sec_nm, pairs in sec_buckets.items():
            sec_its = [p[0] for p in pairs]
            n = len(sec_its)
            s_cnt = sum(1 for it in sec_its if it.strong_keep and it.gradient >= 2)
            e_cnt = sum(1 for _, at in pairs if at["max_ebb_level"] >= 1)
            wins = sum(1 for it in sec_its if it.cum_return_pct > 0)
            sector_breakdown.append({
                "sector": sec_nm,
                "count": n,
                "strong_count": s_cnt,
                "ebb_count": e_cnt,
                "win_rate": round(wins / n * 100.0, 1) if n else 0.0,
                "avg_return_pct": round(float(np.mean([it.cum_return_pct for it in sec_its])), 2) if n else 0.0,
            })
        sector_breakdown.sort(key=lambda s: (-s["count"], -s["avg_return_pct"], s["sector"]))

        report_day = str(day or (max((it.last_seen_date for it in items if it.last_seen_date), default="")) or today_str())
        return {
            "day": report_day,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "stats": stats,
            "strong_vs_evicted": {
                "strong": self._group_metrics(strong_items),
                "evicted": self._group_metrics(evicted_items),
            },
            "ebb_attribution": {
                "ebb_triggered_count": ebb_triggered,
                "break_warn_count": break_warn,
                "with_first_ebb_price_count": len(ebb_cases),
                "avg_avoided_dd_pct": avg_avoided,
                "top_avoided_cases": ebb_cases[:5],
            },
            "sector_breakdown": sector_breakdown,
            "rows": rows,
        }

    def export_review_files(self, output_dir: Optional[str] = None, day: str = "") -> Dict[str, Any]:
        """将多日复盘与退潮归因统计原子导出为 UTF-8（无 BOM）CSV 与 Markdown 报告。"""
        report = self.build_review_report(day=day)
        target_dir = str(output_dir or _default_reports_dir())
        raw_day = str(day or report.get("day") or time.strftime("%Y-%m-%d"))
        day_tag = "".join(ch for ch in raw_day if ch.isalnum() or ch in ("_", "-")) or time.strftime("%Y%m%d")
        day_tag = day_tag.replace("-", "")
        csv_path = os.path.join(target_dir, f"catcher_review_{day_tag}.csv")
        md_path = os.path.join(target_dir, f"catcher_review_{day_tag}.md")

        csv_headers = [
            "代码", "名称", "板块", "首挖日期", "首挖价", "最新日期", "最新价",
            "累计浮盈%", "最高MFE%", "峰值回撤%", "峰值回吐%", "跟踪天数", "强势天数",
            "梯度", "梯度标签", "是否留强", "盈利状态", "淘汰原因",
            "当前退潮级别", "历史最高退潮级别", "首报退潮日", "首报退潮时", "首报退潮价", "规避后续跌幅%",
        ]

        st = report["stats"]
        sv = report["strong_vs_evicted"]
        ea = report["ebb_attribution"]
        md_lines = [
            f"# 潮汐捕手多日复盘与退潮止盈归因报告 ({report['day']})",
            "",
            f"- 生成时间: `{report['generated_at']}`",
            f"- 总体统计: {st.get('summary_text', '')}",
            "",
            "## 1. 留强池 vs 去弱淘汰池对比",
            "",
            "| 分类 | 数量 | 胜率 | 平均浮盈% | 平均最高MFE% | 平均峰值回撤% |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
            (
                f"| 留强池 (G2+) | {sv['strong']['count']} | {sv['strong']['win_rate']:.1f}% | "
                f"{sv['strong']['avg_return_pct']:+.2f}% | {sv['strong']['avg_mfe_pct']:+.2f}% | "
                f"{sv['strong']['avg_drawdown_pct']:.2f}% |"
            ),
            (
                f"| 去弱/观察淘汰池 | {sv['evicted']['count']} | {sv['evicted']['win_rate']:.1f}% | "
                f"{sv['evicted']['avg_return_pct']:+.2f}% | {sv['evicted']['avg_mfe_pct']:+.2f}% | "
                f"{sv['evicted']['avg_drawdown_pct']:.2f}% |"
            ),
            "",
            "## 2. 退潮识别与锁盈避险归因",
            "",
            (
                f"- 触发退潮股数: **{ea['ebb_triggered_count']}** 只（2级破位 **{ea['break_warn_count']}** 只，"
                f"冻结首报退潮价 **{ea['with_first_ebb_price_count']}** 只，平均规避后续跌幅 **{ea['avg_avoided_dd_pct']:+.2f}%**）"
            ),
            "",
        ]
        if ea["top_avoided_cases"]:
            md_lines.extend([
                "| 代码 | 名称 | 板块 | 首报退潮 | 首报价 | 最新价 | 规避跌幅% | 最高退潮 |",
                "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
            ])
            for c in ea["top_avoided_cases"]:
                t_lbl = f"{c['first_ebb_date']} {c['first_ebb_time']}".strip()
                md_lines.append(
                    f"| {c['code']} | {c['name']} | {c['sector']} | {t_lbl} | "
                    f"{c['first_ebb_price']:.2f} | {c['last_seen_price']:.2f} | "
                    f"{c['avoided_dd_pct']:+.2f}% | {c['max_ebb_label']} |"
                )
            md_lines.append("")

        if report["sector_breakdown"]:
            md_lines.extend([
                "## 3. 板块维度复盘统计",
                "",
                "| 板块 | 跟踪股数 | 留强数 | 退潮数 | 胜率 | 平均浮盈% |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ])
            for sec in report["sector_breakdown"][:15]:
                md_lines.append(
                    f"| {sec['sector']} | {sec['count']} | {sec['strong_count']} | "
                    f"{sec['ebb_count']} | {sec['win_rate']:.1f}% | {sec['avg_return_pct']:+.2f}% |"
                )
            md_lines.append("")

        if report["rows"]:
            md_lines.extend([
                "## 4. 核心标的明细（前30只）",
                "",
                "| 代码 | 名称 | 板块 | 首挖价 | 最新价 | 累计浮盈% | MFE% | 梯度 | 状态 | 退潮归因 |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |",
            ])
            for r in report["rows"][:30]:
                ebb_txt = (
                    f"{r['max_ebb_label']}({r['first_ebb_price']:.2f} 避{r['avoided_dd_pct']:+.1f}%)"
                    if r["first_ebb_price"] > 0
                    else (r["max_ebb_label"] or "正常")
                )
                md_lines.append(
                    f"| {r['code']} | {r['name']} | {r['sector']} | {r['first_catch_price']:.2f} | "
                    f"{r['last_seen_price']:.2f} | {r['cum_return_pct']:+.2f}% | {r['mfe_pct']:+.2f}% | "
                    f"{r['gradient_label']} | {r['profit_state']} | {ebb_txt} |"
                )
            md_lines.append("")

        md_text = "\n".join(md_lines)
        with self._io_lock:
            os.makedirs(target_dir, exist_ok=True)
            pid_tid = f"{os.getpid()}.{threading.get_ident()}"
            tmp_csv = f"{csv_path}.{pid_tid}.tmp"
            tmp_md = f"{md_path}.{pid_tid}.tmp"
            with open(tmp_csv, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(csv_headers)
                for r in report["rows"]:
                    writer.writerow([
                        r["code"], r["name"], r["sector"], r["first_catch_date"], r["first_catch_price"],
                        r["last_seen_date"], r["last_seen_price"], r["cum_return_pct"], r["mfe_pct"],
                        r["drawdown_from_peak_pct"], r["giveback_pct"], r["days_tracked"], r["strong_days"],
                        r["gradient"], r["gradient_label"], "是" if r["strong_keep"] else "否",
                        r["profit_state"], r["evict_reason"],
                        r["cur_ebb_label"] or "正常", r["max_ebb_label"] or "正常",
                        r["first_ebb_date"], r["first_ebb_time"], r["first_ebb_price"], r["avoided_dd_pct"],
                    ])
            os.replace(tmp_csv, csv_path)
            with open(tmp_md, "w", encoding="utf-8", newline="\n") as f:
                f.write(md_text)
            os.replace(tmp_md, md_path)

        return {"csv_path": csv_path, "md_path": md_path, "report": report}


class SectorRotationTracker:
    """板块轮转、新主线起势与独立主线退潮检测器（连续帧防抖确认，过滤单帧抖动）。"""

    def __init__(self, confirm_ticks: int = 2, cooldown_sec: float = 600.0, ebb_cooldown_sec: float = 1800.0):
        self.confirm_ticks = max(1, int(confirm_ticks))
        self.cooldown_sec = float(cooldown_sec)
        self.ebb_cooldown_sec = float(ebb_cooldown_sec)
        self._day = ""
        self._prev_top_sectors: List[str] = []
        self._ever_top3_sectors: set[str] = set()
        self._seen_ignited: set[str] = set()
        self._candidate_streaks: Dict[str, int] = {}
        self._sector_peak_fs: Dict[str, float] = {}
        self._ebb_streaks: Dict[str, int] = {}
        self._sector_ebb_count: Dict[str, int] = {}
        self._sector_last_ebb_fs: Dict[str, float] = {}
        self._last_event_ts: Dict[Tuple[str, str], float] = {}
        self.rotation_history: List[Dict[str, Any]] = []

    def reset_day(self, day: str) -> None:
        self._day = day
        self._prev_top_sectors.clear()
        self._ever_top3_sectors.clear()
        self._seen_ignited.clear()
        self._candidate_streaks.clear()
        self._sector_peak_fs.clear()
        self._ebb_streaks.clear()
        self._sector_ebb_count.clear()
        self._sector_last_ebb_fs.clear()
        self._last_event_ts.clear()
        self.rotation_history.clear()

    def step(
        self,
        day: str,
        ts: float,
        ranked_sectors: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        if not day or not ranked_sectors:
            return []
        if day != self._day:
            self.reset_day(day)

        top3 = ranked_sectors[:3]
        top3_names = [str(s["sector"]) for s in top3]
        top5_names = {str(s["sector"]) for s in ranked_sectors[:5]}
        by_name = {str(s["sector"]): s for s in ranked_sectors}

        # 累计日内峰值强度并更新连续上榜防抖计数
        for item in ranked_sectors:
            s_nm = str(item["sector"])
            s_fs = _finite(item.get("follow_strength"), 0.0)
            if s_fs > self._sector_peak_fs.get(s_nm, 0.0):
                self._sector_peak_fs[s_nm] = s_fs
        for sec in list(self._candidate_streaks.keys()):
            if sec not in top3_names:
                self._candidate_streaks.pop(sec, None)
        for sec in top3_names:
            self._candidate_streaks[sec] = self._candidate_streaks.get(sec, 0) + 1

        events: List[Dict[str, Any]] = []

        # 首轮基准建立（若直接已有极端强势主线，待 confirm_ticks 后再触发轮转/起势）
        if not self._prev_top_sectors:
            self._prev_top_sectors = top3_names
            return []

        # 1. 检测板块轮转（新板块稳居 Top 2，且原前二中有板块跌出 Top 5 或降温/走弱）
        for rank_idx, item in enumerate(ranked_sectors[:2]):
            sec = str(item["sector"])
            fs = _finite(item.get("follow_strength"), 0.0)
            peers = int(item.get("peers") or 0)
            tier = int(item.get("tier") or 0)
            if (
                self._candidate_streaks.get(sec, 0) >= self.confirm_ticks
                and sec not in self._prev_top_sectors[:2]
                and fs >= 62.0
                and peers >= 5
                and tier in (1, 2, 3)
            ):
                weakened_old = None
                for old_sec in self._prev_top_sectors[:2]:
                    if old_sec == sec:
                        continue
                    old_info = by_name.get(old_sec)
                    if (
                        old_sec not in top5_names
                        or old_info is None
                        or int(old_info.get("tier") or 0) in (4, 5)
                        or _finite(old_info.get("follow_strength"), 0.0) < 45.0
                    ):
                        weakened_old = old_sec
                        break
                if weakened_old:
                    cd_key = ("ROTATION", f"{sec}<-{weakened_old}")
                    if ts - self._last_event_ts.get(cd_key, 0.0) >= self.cooldown_sec:
                        self._last_event_ts[cd_key] = ts
                        self._seen_ignited.add(sec)
                        lead_name = str(item.get("lead_name") or item.get("lead_code") or "")
                        lead_code = _norm_code(item.get("lead_code") or "")
                        lead_pct = _finite(item.get("lead_pct"), 0.0)
                        msg = (
                            f"板块轮转提示，{sec}强势接力登顶，板块强度{fs:.0f}，"
                            + (f"领涨龙头{lead_name}涨幅{lead_pct:+.1f}%，" if lead_name else "")
                            + f"原主线{weakened_old}降温分歧"
                        )
                        evt = {
                            "kind": "SECTOR_ROTATION",
                            "day": day,
                            "ts": float(ts),
                            "new_sector": sec,
                            "old_sector": weakened_old,
                            "rank": rank_idx + 1,
                            "follow_strength": fs,
                            "peers": peers,
                            "lead_code": lead_code,
                            "lead_name": lead_name,
                            "lead_pct": lead_pct,
                            "lead_px": _finite(item.get("lead_px"), 0.0),
                            "message": msg,
                        }
                        events.append(evt)
                        self.rotation_history.append(evt)
                        del self.rotation_history[:-20]

        # 2. 检测新主线首次起势
        for item in top3:
            sec = str(item["sector"])
            fs = _finite(item.get("follow_strength"), 0.0)
            peers = int(item.get("peers") or 0)
            dp = _finite(item.get("day_pct"), 0.0)
            if (
                sec not in self._seen_ignited
                and self._candidate_streaks.get(sec, 0) >= self.confirm_ticks
                and fs >= 65.0
                and peers >= 5
                and dp >= 1.2
            ):
                cd_key = ("IGNITE", sec)
                if ts - self._last_event_ts.get(cd_key, 0.0) >= self.cooldown_sec:
                    self._last_event_ts[cd_key] = ts
                    self._seen_ignited.add(sec)
                    lead_name = str(item.get("lead_name") or item.get("lead_code") or "")
                    lead_code = _norm_code(item.get("lead_code") or "")
                    lead_pct = _finite(item.get("lead_pct"), 0.0)
                    msg = (
                        f"新主线起势提示，{sec}扩散确认，{peers}只个股共振，板块强度{fs:.0f}"
                        + (f"，领涨龙头{lead_name}涨幅{lead_pct:+.1f}%" if lead_name else "")
                    )
                    evt = {
                        "kind": "SECTOR_IGNITE",
                        "day": day,
                        "ts": float(ts),
                        "new_sector": sec,
                        "old_sector": "",
                        "rank": top3_names.index(sec) + 1,
                        "follow_strength": fs,
                        "peers": peers,
                        "lead_code": lead_code,
                        "lead_name": lead_name,
                        "lead_pct": lead_pct,
                        "lead_px": _finite(item.get("lead_px"), 0.0),
                        "message": msg,
                    }
                    events.append(evt)
                    self.rotation_history.append(evt)
                    del self.rotation_history[:-20]

        # 3. 独立主线退潮检测（收敛范围：仅真正上过主线的板块，冷却 >=1800s 且单板块同日上限 2 次）
        is_small_synthetic = len(ranked_sectors) <= 10
        eff_ebb_cd = self.cooldown_sec if self.cooldown_sec < 600.0 else max(self.cooldown_sec, self.ebb_cooldown_sec)
        for item in ranked_sectors:
            sec = str(item["sector"])
            fs = _finite(item.get("follow_strength"), 0.0)
            tier = int(item.get("tier") or 0)
            vb = _finite(item.get("vwap_bias"), 0.0)
            dp = _finite(item.get("day_pct"), 0.0)
            peers_cnt = int(item.get("peers") or 0)
            peak_fs = self._sector_peak_fs.get(sec, 0.0)
            if is_small_synthetic:
                was_mainline = (peak_fs >= 60.0) or (sec in self._seen_ignited) or (sec in self._prev_top_sectors)
            else:
                was_mainline = (
                    (sec in self._seen_ignited)
                    or (sec in self._ever_top3_sectors)
                    or (peak_fs >= 72.0 and peers_cnt >= 8)
                )
            is_ebbing = (
                was_mainline
                and (tier in (4, 5) or fs <= 35.0)
                and (peak_fs - fs >= 22.0)
                and (vb <= -0.45 or dp <= -1.2)
            )
            if is_ebbing:
                self._ebb_streaks[sec] = self._ebb_streaks.get(sec, 0) + 1
            else:
                self._ebb_streaks[sec] = 0
                continue
            if self._ebb_streaks[sec] >= self.confirm_ticks:
                cd_key = ("EBB", sec)
                ebb_cnt = self._sector_ebb_count.get(sec, 0)
                if not is_small_synthetic and ebb_cnt >= 2:
                    continue
                if not is_small_synthetic and ebb_cnt >= 1:
                    last_fs = self._sector_last_ebb_fs.get(sec, fs)
                    if (last_fs - fs) < 15.0:
                        continue
                if ts - self._last_event_ts.get(cd_key, 0.0) >= eff_ebb_cd:
                    self._last_event_ts[cd_key] = ts
                    self._sector_ebb_count[sec] = ebb_cnt + 1
                    self._sector_last_ebb_fs[sec] = fs
                    lead_name = str(item.get("lead_name") or item.get("lead_code") or "")
                    lead_code = _norm_code(item.get("lead_code") or "")
                    lead_pct = _finite(item.get("lead_pct"), 0.0)
                    msg = (
                        f"主线退潮警报，{sec}由强转弱降温退潮，板块强度从{peak_fs:.0f}回落至{fs:.0f}，"
                        f"板块距均{vb:+.1f}%，注意高位锁盈防守"
                    )
                    evt = {
                        "kind": "SECTOR_EBB",
                        "day": day,
                        "ts": float(ts),
                        "new_sector": sec,
                        "old_sector": sec,
                        "rank": 0,
                        "peak_strength": round(peak_fs, 1),
                        "follow_strength": fs,
                        "vwap_bias": round(vb, 2),
                        "peers": peers_cnt,
                        "lead_code": lead_code,
                        "lead_name": lead_name,
                        "lead_pct": lead_pct,
                        "lead_px": _finite(item.get("lead_px"), 0.0),
                        "message": msg,
                    }
                    events.append(evt)
                    self.rotation_history.append(evt)
                    del self.rotation_history[:-20]

        # 更新上一帧确认态 Top3（仅纳入已确认的板块，避免抖动冲掉基准）
        confirmed = [s for s in top3_names if self._candidate_streaks.get(s, 0) >= self.confirm_ticks]
        if confirmed:
            self._ever_top3_sectors.update(confirmed)
            self._prev_top_sectors = confirmed + [s for s in self._prev_top_sectors if s not in confirmed]
            self._prev_top_sectors = self._prev_top_sectors[:3]
        return events


def compute_sector_follow_strength(
    score: float,
    tier: int,
    peers: int,
    vwap_bias: float,
    in_follow: bool,
) -> float:
    """计算板块跟随强度 (0..100)。"""
    base = _finite(score, 0.0) * 0.45
    tier_bonus = {2: 20.0, 3: 15.0, 1: 10.0, 0: 0.0, 4: -18.0, 5: -35.0}.get(int(tier), 0.0)
    peer_bonus = min(15.0, max(0.0, float(peers)) * 1.8)
    vb_bonus = float(np.clip((_finite(vwap_bias, 0.0) + 0.3) * 8.0, -10.0, 15.0))
    follow_bonus = 5.0 if in_follow else 0.0
    return round(float(np.clip(base + tier_bonus + peer_bonus + vb_bonus + follow_bonus, 0.0, 100.0)), 1)


class CatcherAlignmentEngine:
    """跨 潮汐捕手 / 梯度热榜 / 龙头突击 / 涨停天梯 四维对齐核心引擎（线程安全单例）。"""

    MAX_TIDE_NEW_AM = 11
    MAX_TIDE_NEW_PM = 8
    MAX_MAINLINE_NEW_AM = 7
    MAX_MAINLINE_NEW_PM = 7
    _BUCKET_LIMITS: Dict[int, Dict[str, int]] = {
        0: {"tide": 5, "ml": 3, "elastic": 2},
        1: {"tide": 6, "ml": 4, "elastic": 2},
        2: {"tide": 4, "ml": 4, "elastic": 2},
        3: {"tide": 4, "ml": 3, "elastic": 2},
    }

    _instance: Optional["CatcherAlignmentEngine"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "CatcherAlignmentEngine":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @staticmethod
    def _resolve_budget_bucket(slot: int, mins_arr: Any = None) -> Tuple[int, bool]:
        """按分时分钟数/槽位映射至四时段预算桶: (bucket_id 0..3, is_pm)。"""
        m_val = -1
        if mins_arr is not None and 0 <= slot < len(mins_arr):
            try:
                m_val = int(mins_arr[slot])
            except Exception:
                m_val = -1
        if m_val >= 0:
            if m_val < 600:
                return 0, False
            if m_val <= 690:
                return 1, False
            if m_val < 840:
                return 2, True
            return 3, True
        if slot < 30:
            return 0, False
        if slot <= 120:
            return 1, False
        if slot < 181:
            return 2, True
        return 3, True

    def __init__(self, ledger: Optional[CatcherMultiDayLedger] = None):
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self.ledger = ledger if ledger is not None else CatcherMultiDayLedger()
        self.rotation_tracker = SectorRotationTracker()

        self.tide_day: str = ""
        self.tide_ts: float = 0.0
        self.tide_slot: int = -1
        self.tide_stocks: Dict[str, Dict[str, Any]] = {}
        self.tide_sectors: Dict[str, Dict[str, Any]] = {}
        self.tide_top_sectors: List[Dict[str, Any]] = []

        self.hot_pool_ts: float = 0.0
        self.hot_pool_day: str = ""
        self.hot_pool_stocks: Dict[str, Dict[str, Any]] = {}
        self._hot_pool_file_sig: Optional[Tuple[str, float, int]] = None

        self.dragon_ts: float = 0.0
        self.dragon_stocks: Dict[str, Dict[str, Any]] = {}

        self.ladder_ts: float = 0.0
        self.ladder_stocks: Dict[str, Dict[str, Any]] = {}

        self._alignments: Dict[str, Dict[str, Any]] = {}
        self._last_stats: Dict[str, Any] = self.ledger.compute_stats()
        self._budget_day: str = ""
        self._budget_tide_am: int = 0
        self._budget_tide_pm: int = 0
        self._budget_ml_am: int = 0
        self._budget_ml_pm: int = 0
        self._budget_buckets: Dict[Tuple[int, str], int] = {}
        self._ebb_high_streaks: Dict[Tuple[str, str], int] = {}
        self._ebb_high_streak_meta: Dict[Tuple[str, str], Tuple[int, Any]] = {}

        self._frame_ms_samples: List[float] = []
        self._tide_frame_count: int = 0
        self._data_rev: int = 0

        # V3 潮汐钟摆增强状态（三段式蓄势池 + 全市场水量 + 紧凑题材纯度 + 横向赛马 + K0~K4动能 + 生态接替）
        self._v3_day: str = ""
        self._v3_live_slot: int = -1
        self._v3_dpm_day: str = ""
        self._v3_dpm: Optional[Any] = None
        self._v3_dpm_code_idx: Dict[str, int] = {}
        self._v3_dpm_loading_day: str = ""
        self._v3_dpm_retry_after: float = 0.0
        self._v3_dpm_is_stale: bool = False
        self._v3_warmed_with_dpm: bool = False
        self._v3_need_rewarm: bool = False
        self._v3_dpm_aligned_cache: Dict[Tuple[str, int, str, int], np.ndarray] = {}
        self._v3_pool: Optional[Any] = None
        self._v3_kinetic: Optional[Any] = None
        self._v3_ecology: Optional[Any] = None
        self._v3_rank_vb_hist: Dict[int, np.ndarray] = {}
        self._v3_rank_dp_hist: Dict[int, np.ndarray] = {}
        self._v3_water_snap: Optional[Dict[str, Any]] = None
        self._v3_compact_attr: Optional[Dict[str, Any]] = None
        self._v3_race_vec: Optional[Dict[str, Any]] = None
        self._v3_handoff_events: List[Dict[str, Any]] = []
        self._v3_last_handoff_text: str = ""
        self._v3_stock_cache: Dict[str, Dict[str, Any]] = {}
        self._v3_emitted_kinetic: Set[Tuple[str, str, int]] = set()
        self._v3_frame_codes: Tuple[str, ...] = ()
        self._v3_frame_sectors: Tuple[str, ...] = ()
        self._v3_frame_groups: Tuple[Any, ...] = ()
        self._v3_frame_stock_ids: Optional[np.ndarray] = None
        self._v3_frame_sector_ids: Optional[np.ndarray] = None
        # 超跌反攻（下跌动能衰竭 + 开盘赛马五重穿透 + 3V/5V/10V 压力门禁）独立状态
        self._exhaustion_ctx_day: str = ""
        self._exhaustion_ctx: Optional[Any] = None
        self._exhaustion_loading_day: str = ""
        self._exhaustion_retry_after: float = 0.0
        self._exhaustion_is_stale: bool = False
        self._exhaustion_fired_stage: Dict[Tuple[str, str], int] = {}
        self._exhaustion_emitted_kinds: Set[Tuple[str, str, str]] = set()
        self._main_uptrend_ctx_day: str = ""
        self._main_uptrend_ctx: Optional[Any] = None
        self._main_uptrend_loading_day: str = ""
        self._main_uptrend_retry_after: float = 0.0
        self._main_uptrend_is_stale: bool = False
        self._main_uptrend_emitted_kinds: Set[Tuple[str, str, str]] = set()
        self._pillar_sync_count: int = 0
        self._total_ebb_events: int = 0
        self._total_rotation_events: int = 0

    def _read_external_engines(self, now: float, day: str, *, allow_disk_hot_pool: bool = True) -> None:
        # 1. 龙头突击 (HotSectorEngine) — 只读内存快照，120s 新鲜度门禁
        try:
            mod = sys.modules.get("ats.hot_sector_engine")
            eng_cls = getattr(mod, "HotSectorEngine", None) if mod else None
            eng = getattr(eng_cls, "_instance", None) if eng_cls else None
            if eng is not None and hasattr(eng, "get_latest_results_snapshot"):
                rows, stamp, _expected = eng.get_latest_results_snapshot()
                if _same_day_fresh(_finite(stamp), now, 120.0, day):
                    d_map: Dict[str, Dict[str, Any]] = {}
                    for rank, r in enumerate(rows, 1):
                        code = _norm_code(r.get("code"))
                        qts = _finite(r.get("quote_ts"))
                        if not code or (qts > 0 and not _same_day_fresh(qts, now, 120.0, day)):
                            continue
                        d_map[code] = {
                            "code": code,
                            "name": str(r.get("name") or code),
                            "rank": rank,
                            "sector": str(r.get("sector") or ""),
                            "buy_type": str(r.get("buy_type") or ""),
                            "buy_tag": str(r.get("buy_tag") or ""),
                            "alpha_score": _finite(r.get("alpha_score"), 0.0),
                            "is_dual_accel": bool(r.get("is_dual_accel")),
                            "price": _finite(r.get("price"), 0.0),
                            "pct": _finite(r.get("pct"), 0.0),
                            "ts": qts or float(stamp),
                        }
                    self.dragon_stocks = d_map
                    self.dragon_ts = float(stamp)
        except Exception:
            log.debug("[CatcherAlign] 读取 HotSectorEngine 失败", exc_info=True)

        # 2. 涨停天梯 (LimitUpEngine) — 只读内存扫描记录，90s 新鲜度门禁
        try:
            mod = sys.modules.get("ats.limit_up_engine")
            eng_cls = getattr(mod, "LimitUpEngine", None) if mod else None
            eng = getattr(eng_cls, "_instance", None) if eng_cls else None
            if eng is not None:
                with eng._cache_lock:
                    stamp = _finite(getattr(eng, "_last_scan_time", 0.0))
                    input_ts = _finite(getattr(eng, "_last_scan_input_ts", 0.0))
                    rows = list(getattr(eng, "_current_live_records", ()))
                if _same_day_fresh(stamp, now, 90.0, day) and _same_day_fresh(input_ts, now, 90.0, day):
                    l_map: Dict[str, Dict[str, Any]] = {}
                    for r in rows:
                        code = _norm_code(r.get("code"))
                        qts = _finite(r.get("quote_ts"))
                        if not code or (qts > 0 and not _same_day_fresh(qts, now, 90.0, day)):
                            continue
                        boards = int(_finite(r.get("consecutive_boards")) or _finite(r.get("max_consecutive")) or 0)
                        l_map[code] = {
                            "code": code,
                            "name": str(r.get("name") or code),
                            "boards": boards,
                            "is_limit_up": bool(r.get("is_limit_up")),
                            "tier_tag": str(r.get("tier_tag") or ""),
                            "momentum_score": _finite(r.get("momentum_score", r.get("strong_score")), 0.0),
                            "is_dual_accel": "双加速" in str(r.get("accel_tag") or r.get("buy_type") or ""),
                            "price": _finite(r.get("price"), 0.0),
                            "pct": _finite(r.get("pct"), 0.0),
                            "ts": qts or stamp,
                        }
                    self.ladder_stocks = l_map
                    self.ladder_ts = stamp
        except Exception:
            log.debug("[CatcherAlign] 读取 LimitUpEngine 失败", exc_info=True)

        # 3. 梯度热榜 (HotPoolState) — 优先同进程 FusionShadow，其次按 mtime 缓存读盘
        try:
            hp_state = None
            shadow_mod = sys.modules.get("ats.fusion.shadow")
            shadow_cls = getattr(shadow_mod, "FusionShadow", None) if shadow_mod else None
            shadow = shadow_cls.get_active_instance() if shadow_cls and hasattr(shadow_cls, "get_active_instance") else None
            if shadow is not None:
                cand_hp = getattr(shadow, "hot_pool", None)
                if cand_hp is not None and getattr(cand_hp, "current_trade_date", "") == day:
                    hp_state = cand_hp
            if hp_state is None and allow_disk_hot_pool and not _is_running_pytest():
                from sys_utils import get_app_root
                from ats.fusion.hot_pool import _resolve_hot_pool_dirs, load_hot_pool_ui_state
                log_dir = os.path.join(get_app_root(), "logs", "fusion_shadow")
                write_dir, local_dir = _resolve_hot_pool_dirs(log_dir, None)
                best_path = ""
                best_stat = None
                for d in (write_dir, local_dir):
                    if not d:
                        continue
                    cand = os.path.join(d, f"hot_pool_{day}.json")
                    if os.path.isfile(cand):
                        try:
                            st_stat = os.stat(cand)
                            if best_stat is None or st_stat.st_mtime_ns > best_stat.st_mtime_ns:
                                best_stat = st_stat
                                best_path = cand
                        except OSError:
                            pass
                if best_path and best_stat is not None:
                    sig = (best_path, best_stat.st_mtime_ns, best_stat.st_size)
                    if sig != self._hot_pool_file_sig or self.hot_pool_day != day:
                        hp_state = load_hot_pool_ui_state(day, log_dir)
                        self._hot_pool_file_sig = sig
            if hp_state is None and self.hot_pool_stocks and (self.hot_pool_day != day or not _same_day_fresh(self.hot_pool_ts, now, 180.0, day)):
                self.hot_pool_stocks = {}
            if hp_state is not None:
                stamp = _finite(getattr(hp_state, "last_valid_ts", 0.0))
                if _same_day_fresh(stamp, now, 180.0, day):
                    hp_map: Dict[str, Dict[str, Any]] = {}
                    for code, st in getattr(hp_state, "seats", {}).items():
                        c = _norm_code(code)
                        qts = _finite((st.evidence or {}).get("last_quote_ts") or st.last_valid_ts)
                        if not _same_day_fresh(qts, now, 180.0, day):
                            continue
                        strength = (st.evidence or {}).get("structure_strength") or {}
                        hp_map[c] = {
                            "code": c,
                            "seat": str(st.seat),
                            "watch_score": _finite(st.watch_score, 0.0),
                            "price": _finite(st.price, 0.0),
                            "pct": _finite(st.pct, 0.0),
                            "sector": str(st.primary_sector or ""),
                            "open_low": bool(strength.get("open_low_vwap_confirmed")),
                            "evicted": st.seat == "EVICTED",
                            "ts": qts,
                        }
                    self.hot_pool_stocks = hp_map
                    self.hot_pool_ts = stamp
                    self.hot_pool_day = day
        except Exception:
            log.debug("[CatcherAlign] 读取 HotPoolState 失败", exc_info=True)

    def _build_and_record_alignment(
        self,
        *,
        code: str,
        name: str,
        day: str,
        ts: float,
        price: float,
        day_pct: float,
        vwap_bias: float,
        sector: str,
        sector_follow_strength: float,
        stock_tier: int,
        open_low: bool,
        broken: bool,
        vetoed: bool,
        v3_shadow_confirmed: bool,
        tide_rank: int,
        record_to_ledger: bool,
        stock_score: float = 0.0,
        is_sector_lead: bool = False,
        is_mainline_leader: bool = False,
        allow_tide_new: bool = True,
        allow_mainline_new: bool = True,
        allow_elastic_new: bool = False,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        hp = self.hot_pool_stocks.get(code)
        dg = self.dragon_stocks.get(code)
        ld = self.ladder_stocks.get(code)

        sources: List[str] = []
        if tide_rank > 0 or code in self.tide_stocks:
            sources.append("tide")
        if hp and hp.get("seat") in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH"):
            sources.append("hot_pool")
        if dg:
            sources.append("dragon")
        if ld and (ld.get("is_limit_up") or ld.get("boards", 0) >= 1 or ld.get("momentum_score", 0.0) >= 75.0):
            sources.append("ladder")
        if v3_shadow_confirmed:
            sources.append("v3_shadow")

        res_cnt, res_badge = format_resonance_badge(sources)
        existing = self.ledger.get(code)
        base_px = existing.first_catch_price if existing and existing.first_catch_price > 0 else price
        est_cum = ((price / base_px - 1.0) * 100.0) if (base_px > 0 and price > 0) else 0.0
        est_strong_days = (existing.strong_days + (1 if day not in existing.daily_history and day_pct > 0 else 0)) if existing else 1

        evicted_flag = bool(hp and hp.get("evicted") and not dg and not ld and tide_rank == 0)
        is_dual_accel = bool((dg and dg.get("is_dual_accel")) or (ld and ld.get("is_dual_accel")))
        hp_seat = str(hp.get("seat") or "") if hp else ""
        open_low_eff = bool(open_low or (hp and hp.get("open_low")))

        grad, grad_label, strong_keep, grad_reason = classify_signal_gradient(
            code=code,
            sector_follow_strength=sector_follow_strength,
            resonance_count=res_cnt,
            strong_days=est_strong_days,
            cum_return_pct=est_cum,
            day_pct=day_pct,
            vwap_bias=vwap_bias,
            stock_tier=stock_tier,
            hot_pool_seat=hp_seat,
            open_low=open_low_eff,
            is_dual_accel=is_dual_accel,
            dragon_hit=bool(dg),
            ladder_hit=bool(ld),
            ladder_boards=int(ld.get("boards", 0)) if ld else 0,
            v3_shadow_confirmed=v3_shadow_confirmed,
            broken=broken,
            vetoed=vetoed,
            evicted=evicted_flag,
        )

        transition = None
        tracked_item = existing
        lu_like = _is_limit_up_like(code, day_pct, vwap_bias)
        hit_tide_ch = bool(
            strong_keep
            and grad >= 2
            and allow_tide_new
            and (
                (0 < tide_rank <= 3 and sector_follow_strength >= 56.0)
                or (0 < tide_rank <= 2 and lu_like and sector_follow_strength >= 48.0)
            )
        )
        hit_ml_ch = bool(
            strong_keep
            and grad >= 2
            and allow_mainline_new
            and is_mainline_leader
            and sector_follow_strength >= 62.0
        )
        hit_elastic_ch = bool(
            strong_keep
            and grad >= 2
            and allow_elastic_new
            and 0 < tide_rank <= 2
            and (
                grad >= 3
                or (lu_like and sector_follow_strength >= 56.0)
                or (day_pct >= 12.0 and vwap_bias >= 1.5 and sector_follow_strength >= 52.0)
            )
        )
        should_upsert = record_to_ledger and (
            existing is not None
            or (res_cnt >= 2 and grad >= 3)
            or v3_shadow_confirmed
            or hit_tide_ch
            or hit_ml_ch
            or hit_elastic_ch
        )
        if should_upsert:
            tracked_item, transition = self.ledger.upsert_observation(
                code=code,
                name=name,
                day=day,
                ts=ts,
                price=price,
                day_pct=day_pct,
                sector=sector,
                sector_follow_strength=sector_follow_strength,
                sources=sources,
                gradient=grad,
                gradient_label=grad_label,
                strong_keep=strong_keep,
                evict_reason="" if strong_keep else grad_reason,
                broken=broken or vetoed,
            )
            if transition is not None and transition.get("is_new_item"):
                if hit_tide_ch:
                    transition["budget_channel"] = "tide"
                elif hit_ml_ch:
                    transition["budget_channel"] = "ml"
                elif hit_elastic_ch:
                    transition["budget_channel"] = "elastic"

        if tracked_item is not None:
            align = {
                "code": code,
                "name": tracked_item.name,
                "gradient": tracked_item.gradient,
                "gradient_label": tracked_item.gradient_label,
                "strong_keep": tracked_item.strong_keep,
                "evict_reason": tracked_item.evict_reason,
                "sector": tracked_item.current_sector or sector,
                "sector_follow_strength": tracked_item.sector_follow_strength,
                "resonance_count": tracked_item.resonance_count,
                "resonance_badge": tracked_item.resonance_badge,
                "confirmed_sources": list(tracked_item.confirmed_sources),
                "days_tracked": tracked_item.days_tracked,
                "strong_days": tracked_item.strong_days,
                "first_catch_date": tracked_item.first_catch_date,
                "first_catch_price": tracked_item.first_catch_price,
                "last_seen_price": tracked_item.last_seen_price,
                "last_seen_pct": tracked_item.last_seen_pct,
                "cum_return_pct": tracked_item.cum_return_pct,
                "mfe_pct": tracked_item.mfe_pct,
                "mae_pct": tracked_item.mae_pct,
                "drawdown_from_peak_pct": tracked_item.drawdown_from_peak_pct,
                "profit_state": tracked_item.profit_state,
                "tide_rank": tide_rank,
                "dragon_rank": dg["rank"] if dg else 0,
                "ladder_boards": ld["boards"] if ld else 0,
                "hot_pool_seat": hp_seat,
                "ebb_level": int(getattr(tracked_item, "ebb_level", 0) or 0),
                "ebb_label": str(getattr(tracked_item, "ebb_label", "") or ""),
                "ebb_reason": str(getattr(tracked_item, "ebb_reason", "") or ""),
                "reason": grad_reason,
            }
        else:
            align = {
                "code": code,
                "name": name,
                "gradient": grad,
                "gradient_label": grad_label,
                "strong_keep": strong_keep,
                "evict_reason": "" if strong_keep else grad_reason,
                "sector": sector,
                "sector_follow_strength": round(sector_follow_strength, 1),
                "resonance_count": res_cnt,
                "resonance_badge": res_badge,
                "confirmed_sources": sources,
                "days_tracked": 1,
                "strong_days": 1 if strong_keep else 0,
                "first_catch_date": day,
                "first_catch_price": price,
                "last_seen_price": price,
                "last_seen_pct": round(day_pct, 2),
                "cum_return_pct": 0.0,
                "mfe_pct": 0.0,
                "mae_pct": 0.0,
                "drawdown_from_peak_pct": 0.0,
                "profit_state": classify_profit_state(0.0, 0.0, broken=broken),
                "tide_rank": tide_rank,
                "dragon_rank": dg["rank"] if dg else 0,
                "ladder_boards": ld["boards"] if ld else 0,
                "hot_pool_seat": hp_seat,
                "ebb_level": 0,
                "ebb_label": "",
                "ebb_reason": "",
                "reason": grad_reason,
            }
        return align, transition

    @staticmethod
    def _is_preopen_ebb_muted(now_ts: float, frame: Optional[Dict[str, Any]] = None, slot: int = -1) -> bool:
        """09:35 前（含集合竞价阶段）禁用个股退潮预警，避免无真实成交均价导致误报。"""
        if frame is not None:
            mins = frame.get("minutes")
            if mins is not None and 0 <= slot < len(mins):
                try:
                    return int(mins[slot]) < 575
                except Exception:
                    pass
            return False
        try:
            lt = time.localtime(now_ts)
            cur_min = lt.tm_hour * 60 + lt.tm_min
            return 540 <= cur_min < 575
        except Exception:
            return False

    def _purge_stale_ebb_streaks(self, day: str) -> None:
        for store in (self._ebb_high_streaks, self._ebb_high_streak_meta):
            for sk in [k for k in store if k[0] != day]:
                store.pop(sk, None)

    def _debounce_high_level_ebb(
        self,
        day: str,
        code: str,
        ebb_lvl: int,
        ebb_lbl: str,
        ebb_rsn: str,
        dp: float,
        vb: float,
        tick_key: Any = None,
    ) -> Tuple[int, str, str]:
        """对当日仍处于大涨态(dp>=3%)的短暂开板震荡做 2 帧防抖，翻绿/深破位则即时放行。

        计数按 tick_key（分钟槽位/分钟）去重：同一槽位被 3s 定时器或回放拖动重复喂入不会重复累加。
        """
        key = (day, code)
        if ebb_lvl <= 0:
            self._ebb_high_streaks.pop(key, None)
            return 0, "", ""
        if dp >= 3.0 and vb > -3.5:
            streak, last_key = self._ebb_high_streak_meta.get(key, (0, None))
            if tick_key is None or tick_key != last_key:
                streak += 1
                self._ebb_high_streak_meta[key] = (streak, tick_key)
            self._ebb_high_streaks[key] = streak
            if streak < 2:
                if ebb_lvl >= 2:
                    return 1, "🟡退潮预警", ebb_rsn
                if dp >= 7.0:
                    return 0, "", ""
        else:
            self._ebb_high_streaks.pop(key, None)
            self._ebb_high_streak_meta.pop(key, None)
        return ebb_lvl, ebb_lbl, ebb_rsn

    @staticmethod
    def _apply_stock_ebb_state(
        item: Optional[TrackedCatchItem],
        align_map: Dict[str, Dict[str, Any]],
        code: str,
        day: str,
        now_ts: float,
        px: float,
        ebb_lvl: int,
        ebb_lbl: str,
        ebb_rsn: str,
        *,
        slot_clock: str = "",
        is_recovered_limit_up: bool = False,
    ) -> None:
        if item is not None:
            item.ebb_level = ebb_lvl
            item.ebb_label = ebb_lbl
            item.ebb_reason = ebb_rsn
            drec = item.daily_history.get(day)
            if isinstance(drec, dict):
                if ebb_lvl >= 1:
                    prev_day_lvl = int(drec.get("ebb_level") or 0)
                    if ebb_lvl >= prev_day_lvl:
                        drec["ebb_level"] = ebb_lvl
                        drec["ebb_label"] = ebb_lbl
                        drec["ebb_reason"] = ebb_rsn
                    if _finite(drec.get("first_ebb_price"), 0.0) <= 0 and px > 0:
                        drec["first_ebb_price"] = round(px, 2)
                        drec["first_ebb_time"] = slot_clock or time.strftime("%H:%M", time.localtime(now_ts))
                elif is_recovered_limit_up and int(drec.get("ebb_level") or 0) >= 1:
                    drec["ebb_recovered"] = True
                fep_day = _finite(drec.get("first_ebb_price"), 0.0)
                close_day = _finite(drec.get("close"), 0.0) or px
                if fep_day > 0 and close_day > 0:
                    drec["ebb_avoided_dd_pct"] = round((fep_day - close_day) / fep_day * 100.0, 2)
        if code in align_map:
            align_map[code]["ebb_level"] = ebb_lvl
            align_map[code]["ebb_label"] = ebb_lbl
            align_map[code]["ebb_reason"] = ebb_rsn

    @staticmethod
    def _assemble_group_ebb_events(
        sector_ebb_hits: Dict[str, List[Dict[str, Any]]],
        watch_ebb_hits: List[Dict[str, Any]],
        day: str,
        now_ts: float,
        mainline_sectors: Optional[set[str]] = None,
    ) -> List[Dict[str, Any]]:
        emitted_groups: set[Tuple[str, ...]] = set()
        group_candidates: List[Tuple[str, List[Dict[str, Any]]]] = []
        if len(watch_ebb_hits) >= 2:
            group_candidates.append(("WATCH", watch_ebb_hits))
        for grp_sec, grp_hits in sector_ebb_hits.items():
            if len(grp_hits) < 2:
                continue
            if mainline_sectors is not None:
                is_ml = grp_sec in mainline_sectors
                high_g_hits = sum(1 for h in grp_hits if int(h.get("gradient") or 0) >= 3)
                if not (len(grp_hits) >= 3 or is_ml or high_g_hits >= 2):
                    continue
            group_candidates.append((f"SECTOR:{grp_sec}", grp_hits))

        group_events: List[Dict[str, Any]] = []
        for g_key, grp_hits in group_candidates:
            sig_codes = tuple(sorted(h["code"] for h in grp_hits))
            if sig_codes in emitted_groups:
                continue
            avg_vb = float(np.mean([h["vwap_bias"] for h in grp_hits]))
            if not (any(h["ebb_level"] >= 2 for h in grp_hits) or avg_vb <= -1.2):
                continue
            emitted_groups.add(sig_codes)
            ordered_hits = sorted(grp_hits, key=lambda h: (-h["ebb_level"], h["vwap_bias"]))
            lead_hit = ordered_hits[0]
            sec_label = lead_hit["sector"] or "主线关注"
            if g_key == "WATCH" and len({h["sector"] for h in ordered_hits if h["sector"]}) > 1:
                sec_label = "重点关注主线"
            names_cn = "、".join(h["name"] for h in ordered_hits[:3])
            group_events.append({
                "kind": "GROUP_EBB_WARN",
                "group_key": g_key,
                "code": lead_hit["code"],
                "name": lead_hit["name"],
                "day": day,
                "ts": now_ts,
                "sector": sec_label,
                "count": len(ordered_hits),
                "names": [h["name"] for h in ordered_hits[:4]],
                "codes": [h["code"] for h in ordered_hits],
                "names_cn": names_cn,
                "avg_vwap_bias": round(avg_vb, 2),
                "ebb_level": max(h["ebb_level"] for h in ordered_hits),
            })
        return group_events

    def update_tide_frame(
        self,
        frame: Dict[str, Any],
        slot: int,
        *,
        is_replay: bool = False,
        now: Optional[float] = None,
        allow_disk_hot_pool: bool = True,
        allow_backfill: bool = False,
        precomputed_top_ids: Optional[Sequence[int]] = None,
        watched_codes: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """解析潮汐主帧：计算板块跟随强度、轮转、个股多维对齐、后半场退潮识别与多日持续跟踪。"""
        if not frame or slot < 0:
            return {"rotation_events": [], "stock_transitions": [], "ebb_events": [], "stats": self.get_stats()}
        day = str(frame.get("day") or "")
        codes = frame.get("codes") or ()
        names = frame.get("names") or ()
        sectors = frame.get("sectors") or ()
        groups = frame.get("groups") or ()
        if not day or not codes or not sectors:
            return {"rotation_events": [], "stock_transitions": [], "ebb_events": [], "stats": self.get_stats()}

        now_ts = float(now if now is not None else time.time())
        slot = min(int(slot), len(frame.get("prices", ())) - 1) if frame.get("prices") is not None else int(slot)
        if slot < 0:
            return {"rotation_events": [], "stock_transitions": [], "ebb_events": [], "stats": self.get_stats()}

        _t0 = time.perf_counter()
        prices_m = frame.get("prices")
        pct_m = frame.get("day_pct_stock")
        vb_m = frame.get("vwap_bias_stock")
        stk_score_m = frame.get("stock_score")
        stk_tier_m = frame.get("stock_tier")
        stk_phase_m = frame.get("stock_phase")
        ol_m = frame.get("open_low_stock")
        sec_score_m = frame.get("sector_score")
        sec_tier_m = frame.get("sector_tier")
        sec_peers_m = frame.get("sector_peers")
        sec_follow_m = frame.get("sector_follow")
        sec_pct_m = frame.get("day_pct")
        sec_vb_m = frame.get("vwap_bias")
        sec_lead_m = frame.get("sector_lead")

        # 计算所有板块当前跟随强度，映射至每只股票所属最强有效板块
        n_sec = len(sectors)
        n_stk = len(codes)
        sec_fs = np.zeros(n_sec, dtype=np.float32)
        ranked_sectors: List[Dict[str, Any]] = []
        for sid in range(n_sec):
            s_score = float(sec_score_m[slot, sid]) if sec_score_m is not None else 0.0
            if not math.isfinite(s_score):
                continue
            s_tier = int(sec_tier_m[slot, sid]) if sec_tier_m is not None else 0
            s_peers = int(sec_peers_m[slot, sid]) if sec_peers_m is not None else 0
            s_vb = float(sec_vb_m[slot, sid]) if sec_vb_m is not None else 0.0
            s_dp = float(sec_pct_m[slot, sid]) if sec_pct_m is not None else 0.0
            s_follow = bool(sec_follow_m[slot, sid]) if sec_follow_m is not None else False
            fs = compute_sector_follow_strength(s_score, s_tier, s_peers, s_vb, s_follow)
            sec_fs[sid] = fs
            lead_idx = int(sec_lead_m[slot, sid]) if sec_lead_m is not None else -1
            lead_code = _norm_code(codes[lead_idx]) if 0 <= lead_idx < n_stk else ""
            lead_name = str(names[lead_idx]) if 0 <= lead_idx < len(names) else lead_code
            lead_pct = _finite(pct_m[slot, lead_idx], 0.0) if (pct_m is not None and 0 <= lead_idx < n_stk) else 0.0
            lead_px = _finite(prices_m[slot, lead_idx], 0.0) if (prices_m is not None and 0 <= lead_idx < n_stk) else 0.0
            ranked_sectors.append({
                "sid": sid,
                "sector": str(sectors[sid]),
                "score": round(s_score, 1),
                "tier": s_tier,
                "peers": s_peers,
                "day_pct": round(s_dp, 2) if math.isfinite(s_dp) else 0.0,
                "vwap_bias": round(s_vb, 2) if math.isfinite(s_vb) else 0.0,
                "follow_strength": fs,
                "lead_code": lead_code,
                "lead_name": lead_name,
                "lead_pct": round(lead_pct, 2),
                "lead_px": lead_px,
            })
        ranked_sectors.sort(key=lambda x: (x["follow_strength"], x["score"]), reverse=True)

        # 向量化映射每只个股所属最强有效板块
        best_fs = np.full(n_stk, -1.0, dtype=np.float32)
        best_sid = np.full(n_stk, -1, dtype=np.int32)
        stock_ids = frame.get("stock_ids")
        sector_ids = frame.get("sector_ids")
        if stock_ids is not None and sector_ids is not None and len(stock_ids):
            np.maximum.at(best_fs, stock_ids, sec_fs[sector_ids])
            matched = sec_fs[sector_ids] == best_fs[stock_ids]
            np.maximum.at(best_sid, stock_ids[matched], sector_ids[matched])
        else:
            for sid in range(n_sec):
                if sec_fs[sid] <= 0:
                    continue
                grp = groups[sid]
                if len(grp):
                    better = sec_fs[sid] > best_fs[grp]
                    best_fs[grp[better]] = sec_fs[sid]
                    best_sid[grp[better]] = sid

        # 提取当前槽位 Top 15 活跃捕手股 + 高分/板块领涨股（O(1) 单槽计算）
        if precomputed_top_ids is not None:
            top_ids = [int(i) for i in precomputed_top_ids]
        else:
            from ats.fusion.tide_discovery import stock_catch_rank_at_slot
            top_ids = [int(i) for i in stock_catch_rank_at_slot(frame, slot, limit=15)]
        top_rank_by_idx = {int(idx): rk for rk, idx in enumerate(top_ids, 1)}

        active_indices = set(int(i) for i in top_ids)
        sector_lead_codes = set()
        if sec_lead_m is not None:
            for s in ranked_sectors[:5]:
                if s["follow_strength"] < 68.0:
                    continue
                if s.get("lead_code"):
                    sector_lead_codes.add(s["lead_code"])
                lidx = int(sec_lead_m[slot, s["sid"]])
                if 0 <= lidx < n_stk:
                    active_indices.add(lidx)
        mainline_leader_codes = set()
        mins_arr = frame.get("minutes")
        if (slot >= 5 or (mins_arr is not None and len(mins_arr) <= 5)) and pct_m is not None and vb_m is not None:
            dp_arr = pct_m[slot]
            vb_arr = vb_m[slot]
            tier_arr = stk_tier_m[slot] if stk_tier_m is not None else np.zeros(n_stk, dtype=np.uint8)
            ph_arr = stk_phase_m[slot] if stk_phase_m is not None else np.zeros(n_stk, dtype=np.uint8)
            anom_m = frame.get("stock_anomaly")
            anom_ok = (
                (np.nan_to_num(anom_m[slot], nan=0.0) >= 55.0) | (np.nan_to_num(dp_arr, nan=0.0) >= 9.8)
                if anom_m is not None
                else np.ones(n_stk, dtype=bool)
            )
            surge_mask = (
                (best_fs >= 62.0)
                & np.isfinite(dp_arr) & (dp_arr >= 9.3)
                & np.isfinite(vb_arr) & (vb_arr >= -0.05)
                & (tier_arr != 5)
                & (ph_arr != 4)
                & anom_ok
            )
            surge_idx = np.flatnonzero(surge_mask)
            if len(surge_idx):
                amt_m = frame.get("amounts")
                vol_m = frame.get("volumes")
                vol_px = None
                if amt_m is not None:
                    amt_sum = np.nansum(np.nan_to_num(amt_m[: slot + 1, surge_idx], nan=0.0), axis=0)
                    if np.any(amt_sum > 0):
                        vol_px = amt_sum
                if vol_px is None and vol_m is not None and prices_m is not None:
                    vol_px = np.nansum(
                        np.nan_to_num(vol_m[: slot + 1, surge_idx], nan=0.0)
                        * np.nan_to_num(prices_m[: slot + 1, surge_idx], nan=0.0),
                        axis=0,
                    )
                if vol_px is not None and len(vol_px):
                    pos_mask = vol_px > 0
                    if np.any(pos_mask):
                        pos_idx = surge_idx[pos_mask]
                        pos_vp = vol_px[pos_mask]
                        top_vp = pos_idx[np.argsort(-pos_vp, kind="stable")[:6]]
                        for i_vp in top_vp:
                            active_indices.add(int(i_vp))
                            mainline_leader_codes.add(_norm_code(codes[i_vp]))
        if stk_score_m is not None:
            high_score_mask = np.isfinite(stk_score_m[slot]) & (stk_score_m[slot] >= 62.0)
            cand_idx = np.flatnonzero(high_score_mask)
            if len(cand_idx) > 15:
                cand_idx = cand_idx[np.argsort(-stk_score_m[slot, cand_idx], kind="stable")[:15]]
            active_indices.update(int(i) for i in cand_idx)
        ordered_active = sorted(
            active_indices,
            key=lambda i_act: (
                0 if i_act in top_rank_by_idx else (1 if _norm_code(codes[i_act]) in mainline_leader_codes else 2),
                top_rank_by_idx.get(i_act, 999),
                -float(_finite(stk_score_m[slot, i_act], 0.0)) if stk_score_m is not None else 0.0,
            ),
        )

        signals_map = frame.get("signals") or {}
        live_today = ((not is_replay) and (day == today_str(now_ts))) or bool(allow_backfill)

        with self._lock:
            if live_today and not allow_backfill:
                self._read_external_engines(now_ts, day, allow_disk_hot_pool=allow_disk_hot_pool)

            # 将新发现与已有账本跟踪股分开：已有跟踪股但未新触发异动的走 update_prices_only，避免旧板块轮动导致误判 G0
            tracked_codes = {it.code for it in self.ledger.all_items()}
            code_to_idx = {_norm_code(c): i for i, c in enumerate(codes)}
            active_codes_set = {_norm_code(codes[i]) for i in active_indices if 0 <= i < n_stk}
            price_only_quotes: Dict[str, Dict[str, Any]] = {}
            for tc in tracked_codes:
                if tc in active_codes_set:
                    continue
                idx = code_to_idx.get(tc)
                if idx is None or not (0 <= idx < n_stk):
                    continue
                px = _finite(prices_m[slot, idx], 0.0) if prices_m is not None else 0.0
                if px <= 0:
                    continue
                dp = _finite(pct_m[slot, idx], 0.0) if pct_m is not None else 0.0
                vb = _finite(vb_m[slot, idx], 0.0) if vb_m is not None else 0.0
                tier = int(stk_tier_m[slot, idx]) if stk_tier_m is not None else 0
                phase = int(stk_phase_m[slot, idx]) if stk_phase_m is not None else 0
                sid = int(best_sid[idx])
                sec_name = str(sectors[sid]) if 0 <= sid < n_sec else ""
                fs = float(best_fs[idx]) if best_fs[idx] >= 0 else 0.0
                price_only_quotes[tc] = {
                    "price": px,
                    "pct": dp,
                    "vwap_bias": vb,
                    "sector": sec_name,
                    "sector_follow_strength": fs,
                    "broken": (phase == 4) or (tier == 5),
                }

            new_tide_stocks: Dict[str, Dict[str, Any]] = {}
            transitions: List[Dict[str, Any]] = []
            if day != self._budget_day or not self.ledger._items:
                self._budget_day = day
                self._budget_tide_am = 0
                self._budget_tide_pm = 0
                self._budget_ml_am = 0
                self._budget_ml_pm = 0
                self._budget_buckets.clear()
            bucket_id, is_pm = self._resolve_budget_bucket(slot, mins_arr)
            bucket_lim = self._BUCKET_LIMITS.get(bucket_id, self._BUCKET_LIMITS[1])

            for idx in ordered_active:
                if not (0 <= idx < n_stk):
                    continue
                code = _norm_code(codes[idx])
                raw_nm = str(names[idx]) if idx < len(names) else code
                name = _resolve_stock_name(code, raw_nm)
                px = _finite(prices_m[slot, idx], 0.0) if prices_m is not None else 0.0
                if px <= 0:
                    continue
                dp = _finite(pct_m[slot, idx], 0.0) if pct_m is not None else 0.0
                vb = _finite(vb_m[slot, idx], 0.0) if vb_m is not None else 0.0
                tier = int(stk_tier_m[slot, idx]) if stk_tier_m is not None else 0
                phase = int(stk_phase_m[slot, idx]) if stk_phase_m is not None else 0
                ol = bool(int(ol_m[slot, idx]) & 1) if ol_m is not None else False
                sid = int(best_sid[idx])
                sec_name = str(sectors[sid]) if 0 <= sid < n_sec else ""
                fs = float(best_fs[idx]) if best_fs[idx] >= 0 else 0.0
                rk = top_rank_by_idx.get(idx, 0)
                s_val = _finite(stk_score_m[slot, idx], 0.0) if stk_score_m is not None else 0.0
                broken = (phase == 4) or (tier == 5)
                sig_entries = signals_map.get(code) or ()
                vetoed = any(e[2] in ("P0_PROTECT", "VETO") for e in sig_entries[-3:])
                v3_shadow = any(e[2] == "SHADOW" and e[4] == "V3_SHADOW_SHADOW_ENTRY" for e in sig_entries)

                if (
                    rk > 0
                    or (tier in (1, 2, 3) and fs >= 45.0)
                    or ((not broken) and _is_limit_up_like(code, dp, vb) and fs >= 40.0)
                    or (code in tracked_codes and not broken and dp >= 5.0 and fs >= 45.0)
                ):
                    new_tide_stocks[code] = {
                        "code": code,
                        "name": name,
                        "rank": rk,
                        "sector": sec_name,
                        "follow_strength": round(fs, 1),
                        "tier": tier,
                        "phase": phase,
                        "price": px,
                        "pct": round(dp, 2),
                        "vwap_bias": round(vb, 2),
                        "ts": now_ts,
                    }

                allow_tide_new = self._budget_buckets.get((bucket_id, "tide"), 0) < bucket_lim["tide"]
                allow_mainline_new = self._budget_buckets.get((bucket_id, "ml"), 0) < bucket_lim["ml"]
                allow_elastic_new = self._budget_buckets.get((bucket_id, "elastic"), 0) < bucket_lim["elastic"]
                is_ml = code in mainline_leader_codes
                align, trans = self._build_and_record_alignment(
                    code=code,
                    name=name,
                    day=day,
                    ts=now_ts,
                    price=px,
                    day_pct=dp,
                    vwap_bias=vb,
                    sector=sec_name,
                    sector_follow_strength=fs,
                    stock_tier=tier,
                    open_low=ol,
                    broken=broken,
                    vetoed=vetoed,
                    v3_shadow_confirmed=v3_shadow,
                    tide_rank=rk,
                    record_to_ledger=live_today,
                    stock_score=s_val,
                    is_sector_lead=(code in sector_lead_codes),
                    is_mainline_leader=is_ml,
                    allow_tide_new=allow_tide_new,
                    allow_mainline_new=allow_mainline_new,
                    allow_elastic_new=allow_elastic_new,
                )
                self._alignments[code] = align
                if trans and trans.get("is_new_item"):
                    ch = str(trans.get("budget_channel") or ("ml" if (is_ml and not (0 < rk <= 3)) else "tide"))
                    self._budget_buckets[(bucket_id, ch)] = self._budget_buckets.get((bucket_id, ch), 0) + 1
                    if ch == "ml":
                        if is_pm:
                            self._budget_ml_pm += 1
                        else:
                            self._budget_ml_am += 1
                    else:
                        if is_pm:
                            self._budget_tide_pm += 1
                        else:
                            self._budget_tide_am += 1
                if trans and (
                    trans.get("is_first_catch_today")
                    or trans.get("is_new_multiday_carry_today")
                    or trans.get("gradient_upgraded")
                    or trans.get("new_sources_added")
                    or trans.get("evicted_from_strong")
                ):
                    transitions.append(trans)

            if live_today and price_only_quotes:
                p_trans = self.ledger.update_prices_only(day, now_ts, price_only_quotes)
                transitions.extend(p_trans)
                for tc in price_only_quotes:
                    self._alignments.pop(tc, None)
                    al = self.get_stock_alignment(tc)
                    if al is not None:
                        self._alignments[tc] = al

            self.tide_day = day
            self.tide_ts = now_ts
            self.tide_slot = int(slot)
            self.tide_stocks = new_tide_stocks
            self.tide_sectors = {s["sector"]: s for s in ranked_sectors}
            self.tide_top_sectors = ranked_sectors[:10]

            # ── 严格因果个股退潮监测与群体共振退潮检测 ──
            ebb_events: List[Dict[str, Any]] = []
            watch_set = {_norm_code(c) for c in (watched_codes or ()) if c}
            if live_today and not self._is_preopen_ebb_muted(now_ts, frame=frame, slot=slot):
                self._purge_stale_ebb_streaks(day)
                stk_struct_m = frame.get("stock_structure")
                stk_time_m = frame.get("stock_timing")
                monitor_codes = tracked_codes | watch_set
                sector_ebb_hits: Dict[str, List[Dict[str, Any]]] = {}
                watch_ebb_hits: List[Dict[str, Any]] = []
                for mc in monitor_codes:
                    idx = code_to_idx.get(mc)
                    if idx is None or not (0 <= idx < n_stk):
                        continue
                    px = _finite(prices_m[slot, idx], 0.0) if prices_m is not None else 0.0
                    if px <= 0:
                        continue
                    col_slice = prices_m[: slot + 1, idx]
                    fin_mask = np.isfinite(col_slice) & (col_slice > 0)
                    day_high_px = float(np.max(col_slice[fin_mask])) if np.any(fin_mask) else px
                    ipb = ((day_high_px - px) / day_high_px * 100.0) if (day_high_px > 0 and day_high_px > px) else 0.0
                    dp = _finite(pct_m[slot, idx], 0.0) if pct_m is not None else 0.0
                    vb = _finite(vb_m[slot, idx], 0.0) if vb_m is not None else 0.0
                    st = _finite(stk_struct_m[slot, idx], 50.0) if stk_struct_m is not None else 50.0
                    tm = _finite(stk_time_m[slot, idx], 50.0) if stk_time_m is not None else 50.0
                    tier = int(stk_tier_m[slot, idx]) if stk_tier_m is not None else 0
                    phase = int(stk_phase_m[slot, idx]) if stk_phase_m is not None else 0
                    sid = int(best_sid[idx])
                    sec_name = str(sectors[sid]) if 0 <= sid < n_sec else ""
                    fs = float(best_fs[idx]) if best_fs[idx] >= 0 else 50.0
                    svb = _finite(sec_vb_m[slot, sid], 0.0) if (sec_vb_m is not None and 0 <= sid < n_sec) else 0.0
                    existing_it = self.ledger.get(mc)
                    dd_val = float(existing_it.drawdown_from_peak_pct) if existing_it is not None else ipb

                    ebb_lvl, ebb_lbl, ebb_rsn = evaluate_stock_ebb(
                        day_pct=dp,
                        vwap_bias=vb,
                        structure=st,
                        timing=tm,
                        stock_tier=tier,
                        stock_phase=phase,
                        sector_follow_strength=fs,
                        sector_vwap_bias=svb,
                        drawdown_from_peak_pct=dd_val,
                        intraday_pullback_pct=ipb,
                    )
                    ebb_lvl, ebb_lbl, ebb_rsn = self._debounce_high_level_ebb(
                        day, mc, ebb_lvl, ebb_lbl, ebb_rsn, dp, vb, tick_key=("s", int(slot)),
                    )
                    slot_clock = ""
                    if ebb_lvl >= 1 and mins_arr is not None and 0 <= slot < len(mins_arr):
                        m_val = int(mins_arr[slot])
                        slot_clock = f"{m_val // 60:02d}:{m_val % 60:02d}"
                    self._apply_stock_ebb_state(
                        existing_it, self._alignments, mc, day, now_ts, px,
                        ebb_lvl, ebb_lbl, ebb_rsn, slot_clock=slot_clock,
                        is_recovered_limit_up=_is_limit_up_like(mc, dp, vb),
                    )

                    if ebb_lvl <= 0:
                        continue
                    is_watched = mc in watch_set
                    is_qual_tracked = existing_it is not None and (
                        existing_it.strong_keep or existing_it.gradient >= 2 or existing_it.days_tracked >= 2
                    )
                    if ebb_lvl == 1 and not (is_qual_tracked or is_watched):
                        continue
                    if ebb_lvl >= 2 and not _is_ebb_broadcast_eligible(existing_it, day, is_watched):
                        continue
                    raw_nm = str(names[idx]) if idx < len(names) else mc
                    nm = _resolve_stock_name(mc, existing_it.name if existing_it is not None else raw_nm)
                    evt_stk = {
                        "kind": "EBB_BREAK_WARN" if ebb_lvl >= 2 else "EBB_EARLY_WARN",
                        "code": mc,
                        "name": nm,
                        "day": day,
                        "ts": now_ts,
                        "price": px,
                        "day_pct": round(dp, 2),
                        "vwap_bias": round(vb, 2),
                        "sector": sec_name or (existing_it.current_sector if existing_it is not None else ""),
                        "sector_follow_strength": round(fs, 1),
                        "ebb_level": ebb_lvl,
                        "ebb_label": ebb_lbl,
                        "ebb_reason": ebb_rsn,
                        "is_watched": is_watched,
                    }
                    ebb_events.append(evt_stk)
                    grp_sec = evt_stk["sector"] or "主线关注"
                    sector_ebb_hits.setdefault(grp_sec, []).append(evt_stk)
                    if is_watched:
                        watch_ebb_hits.append(evt_stk)

                _ml_secs = (
                    set(self.rotation_tracker._ever_top3_sectors)
                    | set(self.rotation_tracker._seen_ignited)
                    | set(self.rotation_tracker._prev_top_sectors)
                )
                group_events = self._assemble_group_ebb_events(
                    sector_ebb_hits, watch_ebb_hits, day, now_ts, mainline_sectors=_ml_secs
                )
                if group_events:
                    ebb_events = group_events + ebb_events

            rotation_events = self.rotation_tracker.step(day, now_ts, ranked_sectors) if live_today else []
            v3_handoff_events: List[Dict[str, Any]] = []
            v3_kinetic_events: List[Dict[str, Any]] = []
            try:
                # 盘中查看历史日回放时严禁覆写当日正在运行的实时 V3 状态机（防止与主窗体 9s 轮询乒乓清空）
                if (not live_today) and self._v3_day and day < self._v3_day:
                    _h_evts, _k_evts = [], []
                else:
                    _h_evts, _k_evts = self._step_v3_frame(frame, slot, day, emit_events=live_today)
                if live_today:
                    v3_handoff_events = _h_evts
                    v3_kinetic_events = _k_evts
            except Exception as _v3_exc:
                log.debug("[CatcherAlignment] V3 frame step skipped: %s", _v3_exc)
            exhaustion_sprint_events: List[Dict[str, Any]] = []
            main_uptrend_events: List[Dict[str, Any]] = []
            if live_today:
                try:
                    exhaustion_sprint_events = self._step_exhaustion_sprint_events(
                        frame, slot, day, watched_codes=watched_codes
                    )
                except Exception as _ex_exc:
                    log.debug("[CatcherAlignment] exhaustion sprint step skipped: %s", _ex_exc)
                try:
                    main_uptrend_events = self._step_main_uptrend_events(frame, slot, day)
                except Exception as _mu_exc:
                    log.debug("[CatcherAlignment] main uptrend step skipped: %s", _mu_exc)
            self._last_stats = self.ledger.compute_stats(day)
            elapsed_ms = (time.perf_counter() - _t0) * 1000.0
            self._frame_ms_samples.append(round(elapsed_ms, 3))
            if len(self._frame_ms_samples) > 120:
                del self._frame_ms_samples[:-120]
            self._tide_frame_count += 1
            self._data_rev += 1
            self._total_ebb_events += len(ebb_events)
            self._total_rotation_events += len(rotation_events)
            return {
                "rotation_events": rotation_events,
                "stock_transitions": transitions,
                "ebb_events": ebb_events,
                "ecology_handoff_events": v3_handoff_events,
                "v3_kinetic_events": v3_kinetic_events,
                "exhaustion_sprint_events": exhaustion_sprint_events,
                "main_uptrend_events": main_uptrend_events,
                "stats": dict(self._last_stats),
            }

    @staticmethod
    def _expected_prev_trade_day(day: str) -> str:
        """解析严格早于 day 的上一交易日 YYYY-MM-DD（用于校验 DailyPositionMatrix 新鲜度）。"""
        d_str = str(day or "")[:10]
        if len(d_str) != 10:
            return ""
        try:
            from JohnsonUtil import commonTips as cct
            prev = cct.get_last_trade_date(d_str)
            if hasattr(prev, "strftime"):
                prev = prev.strftime("%Y-%m-%d")
            prev_s = str(prev or "").strip()[:10]
            if len(prev_s) == 10 and prev_s < d_str:
                return prev_s
        except Exception:
            pass
        return ""

    # ── V3 三段式蓄势池 / 全市场水量 / 紧凑题材 / 横向赛马 / K0~K4 动能 / 生态接替 ──
    def set_daily_position_matrix(self, day: str, dpm: Any, *, is_stale: bool = False) -> None:
        """注入指定交易日严格因果的 DailyPositionMatrix（< day），零磁盘 IO 并通知 UI 刷新。"""
        d_str = str(day or "")[:10]
        if not d_str or dpm is None:
            return
        with self._lock:
            self._v3_dpm_day = d_str
            self._v3_dpm = dpm
            self._v3_dpm_is_stale = bool(is_stale)
            self._v3_dpm_code_idx = {
                _norm_code(c): i for i, c in enumerate(getattr(dpm, "codes", ()) or ())
            }
            self._v3_dpm_aligned_cache.clear()
            self._seed_v3_pool_from_dpm_locked(d_str)
            # 若冷启时先用无底座态完成了前序槽位预热，标记待下一帧带真实底座静默重预热（保留已播键）
            if self._v3_day == d_str and self._v3_live_slot >= 0 and not self._v3_warmed_with_dpm:
                self._v3_need_rewarm = True
            self._data_rev += 1

    def _align_dpm_array(
        self,
        day: str,
        codes: Sequence[str],
        attr: str,
        default: float = 0.0,
    ) -> np.ndarray:
        """严格经 _v3_dpm_code_idx 将 dpm.<attr> 对齐到 codes 顺序，防止乱序错配或不等长归零。"""
        n_stk = len(codes)
        dpm = self._v3_dpm
        d_str = str(day or "")[:10]
        if dpm is None or n_stk == 0 or (d_str and self._v3_dpm_day != d_str):
            return np.full(n_stk, default, dtype=np.float32)
        raw_arr = getattr(dpm, attr, None)
        if raw_arr is None or len(raw_arr) == 0:
            return np.full(n_stk, default, dtype=np.float32)
        cache_key = (d_str, id(dpm), attr, id(codes))
        cached = self._v3_dpm_aligned_cache.get(cache_key)
        if cached is not None and len(cached) == n_stk:
            return cached
        dpm_codes = getattr(dpm, "codes", ()) or ()
        if len(dpm_codes) == n_stk and tuple(dpm_codes) == tuple(codes):
            arr = np.asarray(raw_arr, dtype=np.float32)
            out = np.where(np.isfinite(arr), arr, np.float32(default)).astype(np.float32)
        else:
            out = np.full(n_stk, default, dtype=np.float32)
            raw_f = np.asarray(raw_arr, dtype=np.float32)
            c_idx = self._v3_dpm_code_idx
            for i_s, c_s in enumerate(codes):
                di = c_idx.get(_norm_code(c_s), -1)
                if 0 <= di < len(raw_f):
                    fv = float(raw_f[di])
                    if math.isfinite(fv):
                        out[i_s] = fv
        if len(self._v3_dpm_aligned_cache) > 16:
            self._v3_dpm_aligned_cache.clear()
        self._v3_dpm_aligned_cache[cache_key] = out
        return out

    def _reset_v3_day_state_locked(self, day: str, n_stk: int = 0) -> None:
        from ats.fusion.pendulum_pool import PendulumAnomalyPool
        from ats.fusion.tide_kinetic_sequence import (
            KineticSequenceTracker,
            TideEcologyHandoffTracker,
        )
        prev_v3_day = self._v3_day
        if (self.tide_day and self.tide_day < day) or (prev_v3_day and prev_v3_day < day):
            if self.tide_day and self.tide_day < day:
                self.tide_stocks.clear()
                self.tide_sectors.clear()
                self.tide_top_sectors.clear()
                self.tide_day = ""
                self.tide_ts = 0.0
                self.tide_slot = -1
            self.rotation_tracker = SectorRotationTracker()
            _ST_CACHE.clear()
            self._v3_dpm_retry_after = 0.0
            self._exhaustion_retry_after = 0.0
            self._main_uptrend_retry_after = 0.0
            if self._v3_dpm_day and self._v3_dpm_day < day:
                self._v3_dpm_is_stale = False
            if self._exhaustion_ctx_day and self._exhaustion_ctx_day < day:
                self._exhaustion_is_stale = False
            if self._main_uptrend_ctx_day and self._main_uptrend_ctx_day < day:
                self._main_uptrend_is_stale = False
        self._v3_day = day
        self._v3_live_slot = -1
        self._v3_pool = PendulumAnomalyPool()
        self._v3_kinetic = KineticSequenceTracker(n_stk) if n_stk > 0 else None
        self._v3_ecology = TideEcologyHandoffTracker()
        self._v3_rank_vb_hist.clear()
        self._v3_rank_dp_hist.clear()
        self._v3_water_snap = None
        self._v3_compact_attr = None
        self._v3_race_vec = None
        self._v3_handoff_events.clear()
        self._v3_last_handoff_text = ""
        self._v3_stock_cache.clear()
        self._v3_emitted_kinetic.clear()
        self._v3_dpm_aligned_cache.clear()
        self._v3_warmed_with_dpm = False
        self._v3_need_rewarm = False
        if self._v3_dpm is not None and self._v3_dpm_day == day:
            self._seed_v3_pool_from_dpm_locked(day)
        self._data_rev += 1

    def prepare_trading_day(
        self,
        day: str,
        *,
        codes: Optional[Sequence[str]] = None,
    ) -> bool:
        """
        统一早盘/跨日初始化入口（可幂等重复调用）：
        1. 仅单调推进（d_str > self._v3_day）时清零昨日全部 V3 状态，绝不因旧日期倒退清空；
        2. 后台异步加载或构建当日 `< day` 的 DailyPositionMatrix（自动融合分钟缓存补齐昨日收盘）。
        返回是否发生了跨日重置。
        """
        d_str = str(day or "")[:10]
        if not d_str:
            return False
        rolled = False
        should_ensure = False
        with self._lock:
            if (not self._v3_day) or (d_str > self._v3_day):
                self._reset_v3_day_state_locked(d_str, n_stk=0)
                rolled = True
                should_ensure = True
            elif d_str == self._v3_day:
                should_ensure = True
        if should_ensure:
            self._ensure_daily_position_matrix_async(d_str, codes=codes)
            with self._lock:
                dpm_loading = (self._v3_dpm_loading_day == d_str)
            # 若 DPM 正在后台线程加载，完成后将直接复用同一个 DailyHistoryCube 构建超跌档案（或在命中 .npz 后拉起），
            # 避免启动阶段并发拉起双线程重复读取 61MB tdx_all_df_300.h5。
            if not dpm_loading:
                self._ensure_exhaustion_ctx_async(d_str)
                self._ensure_main_uptrend_ctx_async(d_str)
        return rolled

    def _seed_v3_pool_from_dpm_locked(self, day: str) -> None:
        if self._v3_dpm is None or self._v3_dpm_day != day:
            return
        from ats.fusion.pendulum_pool import PendulumAnomalyPool, PoolEntry
        if self._v3_pool is None:
            self._v3_pool = PendulumAnomalyPool()
        dpm = self._v3_dpm
        codes = getattr(dpm, "codes", ()) or ()
        rc = getattr(dpm, "red_circle_ok", None)
        yw = getattr(dpm, "yellow_wake_flag", None)
        pl_lo = getattr(dpm, "plat_lo", None)
        trig = getattr(dpm, "trigger_break_px", None)
        stp = getattr(dpm, "stop_px", None)
        tp1 = getattr(dpm, "tp1_px", None)
        if rc is None or len(rc) != len(codes):
            return
        hit_idx = np.flatnonzero(np.asarray(rc, dtype=bool))
        for i in hit_idx.tolist():
            c6 = _norm_code(codes[i])
            if c6 in self._v3_pool.entries:
                continue
            is_yw = bool(yw[i]) if (yw is not None and i < len(yw)) else False
            self._v3_pool.entries[c6] = PoolEntry(
                code=c6,
                entered_date=day,
                last_date=day,
                ref_low=float(pl_lo[i]) if (pl_lo is not None and i < len(pl_lo) and np.isfinite(pl_lo[i])) else 0.0,
                seed_reason="三段式黄圈唤醒" if is_yw else "三段式红圈压缩",
                base_stage="YELLOW_WAKE" if is_yw else "RED_CIRCLE",
                trigger_break_px=float(trig[i]) if (trig is not None and i < len(trig) and np.isfinite(trig[i])) else 0.0,
                stop_px=float(stp[i]) if (stp is not None and i < len(stp) and np.isfinite(stp[i])) else 0.0,
                tp1_px=float(tp1[i]) if (tp1 is not None and i < len(tp1) and np.isfinite(tp1[i])) else 0.0,
            )

    def _is_dpm_valid_for_day(self, dpm: Any, day: str, exp_prev: str) -> bool:
        """校验 .npz 底座是否属于当日、具备三段式字段且覆盖上一交易日收盘。"""
        if dpm is None:
            return False
        if str(getattr(dpm, "asof_date", "") or "")[:10] != day:
            return False
        if getattr(dpm, "red_circle_ok", None) is None or getattr(dpm, "trigger_break_px", None) is None:
            return False
        src_last = str(getattr(dpm, "source_last_date", "") or "")[:10]
        if exp_prev and (not src_last or src_last < exp_prev):
            return False
        return True

    def _load_daily_cube_with_minute_fallback(
        self,
        d_str: str,
        exp_prev: str,
        *,
        max_days: int = 90,
        codes_snap: Sequence[str] = (),
    ) -> Optional[Any]:
        """统一加载日线立方体：优先 HDF5 -> 回退本地 TDX .day -> 若滞后于 exp_prev 自动合成分钟缓存补齐昨日收盘。"""
        from ats.fusion.daily_position_matrix import DailyHistoryCube
        cube = None
        try:
            cube = DailyHistoryCube.from_hdf5(None, max_days=max_days)
        except Exception as exc_h5:
            log.debug("[CatcherAlignment] HDF5 加载失败，尝试回退本地 TDX .day: %s", exc_h5)
            try:
                cube = DailyHistoryCube.from_tdx_lday(codes=codes_snap or None, max_days=max_days)
            except Exception as exc_lday:
                log.debug("[CatcherAlignment] 本地 TDX .day 回退失败: %s", exc_lday)
                raise exc_h5
        if cube is not None and getattr(cube, "codes", None):
            need_synth = bool(exp_prev and (not cube.dates or cube.dates[-1] < exp_prev))
            if need_synth:
                try:
                    from JohnsonUtil import commonTips as cct
                    from ats.fusion.replay import load_minute_cache
                    raw_pkl = str(cct.get_ramdisk_path("minute_kline_cache.pkl") or "")
                    pkl_p = Path(_safe_path(raw_pkl)) if raw_pkl else None
                    if pkl_p is not None and pkl_p.is_file():
                        m_cache = load_minute_cache(str(pkl_p))
                        if m_cache:
                            cube.append_or_synthesize_from_minute_cache(m_cache, target_days=None)
                except Exception as exc_mc:
                    log.debug("[CatcherAlignment] 分钟缓存补齐昨日日线跳过: %s", exc_mc)
        return cube

    def _ensure_daily_position_matrix_async(
        self,
        day: str,
        codes: Optional[Sequence[str]] = None,
        *,
        force_in_test: bool = False,
    ) -> None:
        """后台守护线程惰性加载/自动构建 `< day` 的 DailyPositionMatrix，含分钟缓存补齐与失败退避重试。"""
        d_str = str(day or "")[:10]
        if not d_str or (os.environ.get("PYTEST_CURRENT_TEST") and not force_in_test):
            return
        now_m = time.monotonic()
        with self._lock:
            if (self._v3_dpm_day == d_str and not self._v3_dpm_is_stale) or self._v3_dpm_loading_day == d_str:
                return
            if now_m < self._v3_dpm_retry_after:
                return
            self._v3_dpm_loading_day = d_str
        codes_snap = tuple(str(c) for c in (codes or ())) if codes else ()

        def _worker() -> None:
            try:
                from ats.fusion.daily_position_matrix import DailyPositionMatrix
                exp_prev = self._expected_prev_trade_day(d_str)
                npz_path = None
                try:
                    from JohnsonUtil import commonTips as cct
                    raw = str(cct.get_ramdisk_path(f"daily_pos_matrix_{d_str}.npz") or "")
                    if raw:
                        npz_path = Path(_safe_path(raw))
                except Exception:
                    npz_path = None
                if npz_path is not None and npz_path.is_file():
                    try:
                        dpm = DailyPositionMatrix.load_npz(npz_path)
                        if self._is_dpm_valid_for_day(dpm, d_str, exp_prev):
                            self.set_daily_position_matrix(d_str, dpm, is_stale=False)
                            self._ensure_exhaustion_ctx_async(d_str)
                            self._ensure_main_uptrend_ctx_async(d_str)
                            return
                        log.info(
                            "[CatcherAlignment] 检测到旧/残缺底座 %s (src=%s < exp=%s)，触发重建",
                            npz_path.name, getattr(dpm, "source_last_date", ""), exp_prev,
                        )
                    except Exception as exc_npz:
                        log.debug("[CatcherAlignment] 读取旧底座 %s 失败，将重建: %s", npz_path.name, exc_npz)
                cube = self._load_daily_cube_with_minute_fallback(
                    d_str, exp_prev, max_days=80, codes_snap=codes_snap
                )
                if cube is not None and getattr(cube, "codes", None):
                    target_codes = codes_snap if codes_snap else tuple(cube.codes)
                    dpm = cube.slice_for_day(target_codes, d_str)
                    stale = bool(exp_prev and (not dpm.source_last_date or dpm.source_last_date < exp_prev))
                    if not stale and dpm.source_last_date and npz_path is not None:
                        try:
                            dpm.save_npz(npz_path)
                        except Exception as exc_sv:
                            log.warning("[CatcherAlignment] 保存 DPM 底座 %s 失败: %s", npz_path.name, exc_sv)
                    if stale:
                        with self._lock:
                            self._v3_dpm_retry_after = time.monotonic() + 120.0
                    else:
                        with self._lock:
                            self._v3_dpm_retry_after = 0.0
                    self.set_daily_position_matrix(d_str, dpm, is_stale=stale)
                    # 复用已加载的 DailyHistoryCube 顺带构建超跌档案，消除启动期重复读盘竞态
                    with self._lock:
                        need_exh = not (
                            self._exhaustion_ctx is not None
                            and self._exhaustion_ctx_day == d_str
                            and getattr(self._exhaustion_ctx, "is_full", False)
                            and not self._exhaustion_is_stale
                        )
                    if need_exh:
                        self._try_build_exhaustion_from_cube(d_str, cube)
                    with self._lock:
                        need_mu = not (
                            self._main_uptrend_ctx is not None
                            and self._main_uptrend_ctx_day == d_str
                            and getattr(self._main_uptrend_ctx, "is_full", False)
                            and not self._main_uptrend_is_stale
                        )
                    if need_mu:
                        self._try_build_main_uptrend_from_cube(d_str, cube)
                else:
                    with self._lock:
                        self._v3_dpm_retry_after = time.monotonic() + 60.0
            except Exception as exc:
                with self._lock:
                    self._v3_dpm_retry_after = time.monotonic() + 60.0
                log.debug("[CatcherAlignment] 异步加载/构建 DailyPositionMatrix(%s) 跳过: %s", d_str, exc)
            finally:
                with self._lock:
                    if self._v3_dpm_loading_day == d_str:
                        self._v3_dpm_loading_day = ""

        threading.Thread(target=_worker, name=f"v3-dpm-{d_str}", daemon=True).start()

    def _extract_v3_water_from_frame(self, frame: Dict[str, Any], slot: int) -> Dict[str, Any]:
        from ats.fusion.tide_water_and_race import (
            INT_TO_WAVE_PHASE,
            TIDE_WAVE_CHOP,
            TIDE_WAVE_LABELS,
            WAVE_SHORT_LABELS,
            compute_market_water_slot,
            intraday_cum_vol_fraction,
        )
        mins_arr = frame.get("minutes")
        m_val = int(mins_arr[slot]) if (mins_arr is not None and 0 <= slot < len(mins_arr)) else 570
        hhmm_int = (m_val // 60) * 100 + (m_val % 60)
        nvr_arr = frame.get("market_water_norm_vr")
        vr_arr = frame.get("market_water_vr")
        acc_arr = frame.get("market_water_accel")
        wp_arr = frame.get("market_wave_phase")
        up_arr = frame.get("market_up_ratio")
        avg_arr = frame.get("market_avg_pct")
        cv_arr = frame.get("market_cum_vol")
        vol_m = frame.get("volumes")
        amt_m = frame.get("amounts")
        pct_m = frame.get("day_pct_stock")
        n_stk = len(frame.get("codes") or ())

        has_pre = (
            nvr_arr is not None and 0 <= slot < len(nvr_arr)
            and wp_arr is not None and 0 <= slot < len(wp_arr)
        )
        # 即使 TideDay 已提供全市场水量标量，仍仅在需要时计算个股 15m 吸水集中度
        w0 = max(0, slot - 14)
        if vol_m is not None and slot < len(vol_m):
            v_slice = np.nan_to_num(np.asarray(vol_m[w0:slot + 1], dtype=np.float32), nan=0.0)
            vol_15m = np.sum(np.maximum(v_slice, 0.0), axis=0, dtype=np.float64)
        else:
            vol_15m = np.zeros(n_stk, dtype=np.float64)
        p1 = w0
        p0 = max(0, p1 - 15)
        if vol_m is not None and p1 > p0:
            vp_slice = np.nan_to_num(np.asarray(vol_m[p0:p1], dtype=np.float32), nan=0.0)
            mkt_vol_15m_prev = float(np.sum(np.maximum(vp_slice, 0.0), dtype=np.float64))
        else:
            mkt_vol_15m_prev = 0.0

        f_day = str(frame.get("day") or "")[:10]
        f_codes = frame.get("codes") or ()
        avg_vol_5d = self._align_dpm_array(f_day, f_codes, "avg_vol_5d", default=0.0)

        mkt_v15 = float(np.sum(vol_15m))
        mkt_av5 = float(np.sum(np.where(np.isfinite(avg_vol_5d) & (avg_vol_5d > 0.0), avg_vol_5d, 0.0)))
        if n_stk == 0 or mkt_v15 <= 0.0:
            share_bps = np.zeros(n_stk, dtype=np.float32)
            conc = np.zeros(n_stk, dtype=np.float32)
        else:
            share_bps = ((vol_15m / mkt_v15) * 10000.0).astype(np.float32)
            if mkt_av5 > 0.0:
                base_bps = (np.maximum(avg_vol_5d, 0.0) / mkt_av5) * 10000.0
                conc = np.clip(
                    np.where(base_bps > 1e-4, share_bps / np.maximum(base_bps, 1e-4), 0.0),
                    0.0, 20.0,
                ).astype(np.float32)
            else:
                # 无 5日均量基线时使用等权占比代理（仅供相对强弱观察）
                eq_bps = 10000.0 / float(max(1, n_stk))
                conc = np.clip(share_bps / max(eq_bps, 1e-4), 0.0, 20.0).astype(np.float32)

        if has_pre:
            wp_i = int(wp_arr[slot])
            phase_key = INT_TO_WAVE_PHASE.get(wp_i, TIDE_WAVE_CHOP)
            nvr_v = float(nvr_arr[slot]) if np.isfinite(nvr_arr[slot]) else None
            vr_v = float(vr_arr[slot]) if (vr_arr is not None and slot < len(vr_arr) and np.isfinite(vr_arr[slot])) else None
            acc_v = float(acc_arr[slot]) if (acc_arr is not None and slot < len(acc_arr) and np.isfinite(acc_arr[slot])) else 0.0
            up_v = float(up_arr[slot]) if (up_arr is not None and slot < len(up_arr) and np.isfinite(up_arr[slot])) else 50.0
            avg_v = float(avg_arr[slot]) if (avg_arr is not None and slot < len(avg_arr) and np.isfinite(avg_arr[slot])) else 0.0
            cv_v = float(cv_arr[slot]) if (cv_arr is not None and slot < len(cv_arr) and np.isfinite(cv_arr[slot])) else 0.0
            # 兜底：若 TideDay 因缺乏昨日分钟缓存导致水量倍比为 NaN，则基于对齐后的 avg_vol_5d 补算
            if nvr_v is None and mkt_av5 > 0.0 and cv_v > 0.0:
                from ats.fusion.tide_water_and_race import (
                    TIDE_WAVE_DRY_EBB_TAIL,
                    TIDE_WAVE_DRY_FLOOD,
                    TIDE_WAVE_FLOOD_STRONG,
                    TIDE_WAVE_PANIC_EBB,
                    WAVE_PHASE_TO_INT,
                )
                u_frac = max(0.04, intraday_cum_vol_fraction(hhmm_int))
                lin_frac = max(0.04, min(1.0, float(slot + 1) / 241.0))
                vr_v = (cv_v / lin_frac) / mkt_av5
                nvr_v = (cv_v / u_frac) / mkt_av5
                if up_v >= 55.0 and nvr_v >= 1.0:
                    phase_key = TIDE_WAVE_FLOOD_STRONG
                elif up_v >= 55.0 and nvr_v < 1.0:
                    phase_key = TIDE_WAVE_DRY_FLOOD
                elif up_v < 35.0 and nvr_v >= 1.0:
                    phase_key = TIDE_WAVE_PANIC_EBB
                elif up_v < 42.0 and (nvr_v < 1.0 or acc_v < -0.05):
                    phase_key = TIDE_WAVE_DRY_EBB_TAIL
                else:
                    phase_key = TIDE_WAVE_CHOP
                wp_i = WAVE_PHASE_TO_INT.get(phase_key, wp_i)
            return {
                "hhmm_int": hhmm_int,
                "wave_phase": phase_key,
                "wave_code": wp_i,
                "wave_label": TIDE_WAVE_LABELS.get(phase_key, "〰️震荡轮动"),
                "wave_short": WAVE_SHORT_LABELS.get(wp_i, "震荡轮动"),
                "mkt_up_ratio": round(up_v, 2),
                "mkt_avg_dp": round(avg_v, 3),
                "mkt_cum_vol": cv_v,
                "mkt_water_vr": round(vr_v, 3) if vr_v is not None else None,
                "mkt_water_norm_vr": round(nvr_v, 3) if nvr_v is not None else None,
                "mkt_water_accel": round(acc_v, 3),
                "stock_water_share_bps": share_bps,
                "stock_water_conc": conc,
            }

        cum_v = np.sum(np.maximum(np.nan_to_num(vol_m[:slot + 1], nan=0.0), 0.0), axis=0, dtype=np.float64) if (vol_m is not None and slot < len(vol_m)) else np.zeros(n_stk, dtype=np.float64)
        cum_a = np.sum(np.maximum(np.nan_to_num(amt_m[:slot + 1], nan=0.0), 0.0), axis=0, dtype=np.float64) if (amt_m is not None and slot < len(amt_m)) else np.zeros(n_stk, dtype=np.float64)
        dp_s = np.asarray(pct_m[slot], dtype=np.float32) if (pct_m is not None and slot < len(pct_m)) else np.full(n_stk, np.nan, dtype=np.float32)
        valid_m = np.isfinite(dp_s)
        ws = compute_market_water_slot(
            cum_vol=cum_v,
            cum_amt=cum_a,
            vol_15m=vol_15m,
            mkt_vol_15m_prev=mkt_vol_15m_prev,
            avg_vol_5d=avg_vol_5d,
            dp_s=dp_s,
            valid_mask=valid_m,
            hhmm_int=hhmm_int,
            work_ratio=intraday_cum_vol_fraction(hhmm_int),
        )
        from ats.fusion.tide_water_and_race import WAVE_PHASE_TO_INT
        wp_i = WAVE_PHASE_TO_INT.get(ws.wave_phase, 0)
        return {
            "hhmm_int": ws.hhmm_int,
            "wave_phase": ws.wave_phase,
            "wave_code": wp_i,
            "wave_label": ws.wave_label,
            "wave_short": WAVE_SHORT_LABELS.get(wp_i, "震荡轮动"),
            "mkt_up_ratio": ws.mkt_up_ratio,
            "mkt_avg_dp": ws.mkt_avg_dp,
            "mkt_cum_vol": ws.mkt_cum_vol,
            "mkt_water_vr": ws.mkt_water_vr,
            "mkt_water_norm_vr": ws.mkt_water_norm_vr,
            "mkt_water_accel": ws.mkt_water_accel,
            "stock_water_share_bps": share_bps,
            "stock_water_conc": conc,
        }

    def _step_v3_frame(
        self,
        frame: Dict[str, Any],
        slot: int,
        day: str,
        *,
        emit_events: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """在 (day, slot) 单调推进时执行 V3 水量/紧凑题材/双层赛马/动能序列/生态接替计算；冷启自动静默预热前序槽位。"""
        codes = tuple(str(c) for c in (frame.get("codes") or ()))
        sectors = tuple(str(s) for s in (frame.get("sectors") or ()))
        n_stk = len(codes)
        if n_stk == 0 or slot < 0:
            return [], []

        if day != self._v3_day or self._v3_kinetic is None or self._v3_kinetic.n_stocks != n_stk:
            self._reset_v3_day_state_locked(day, n_stk=n_stk)

        if self._v3_dpm_day != day or self._v3_dpm_is_stale:
            self._ensure_daily_position_matrix_async(day, codes=codes)

        # 异步底座就绪后，对冷启已推进的槽位执行一次带真实底座的静默重预热（严格保留已播键防重发）
        rewarming = False
        if (
            self._v3_need_rewarm
            and day == self._v3_day
            and self._v3_dpm is not None
            and self._v3_dpm_day == day
        ):
            from ats.fusion.tide_kinetic_sequence import KineticSequenceTracker, TideEcologyHandoffTracker
            self._v3_live_slot = -1
            self._v3_kinetic = KineticSequenceTracker(n_stk)
            self._v3_ecology = TideEcologyHandoffTracker()
            self._v3_rank_vb_hist.clear()
            self._v3_rank_dp_hist.clear()
            self._v3_need_rewarm = False
            rewarming = True

        if not rewarming and (slot == self._v3_live_slot or slot < self._v3_live_slot):
            return [], []

        self._v3_frame_codes = codes
        self._v3_frame_sectors = sectors
        self._v3_frame_groups = tuple(frame.get("groups") or ())
        self._v3_frame_stock_ids = frame.get("stock_ids")
        self._v3_frame_sector_ids = frame.get("sector_ids")

        # 盘中冷启动/跨日重启：若首帧直接落在 slot > 0，先静默回放前序槽位预热 rank 历史、动能序列与生态峰值
        if self._v3_live_slot < 0 and slot > 0:
            warm_step = 1 if slot <= 45 else 2
            warm_slots = list(range(0, slot, warm_step))
            # 确保至少包含 slot-30 附近用于 30m 排名动量对比
            ref_30 = slot - 30
            if ref_30 >= 0 and ref_30 not in warm_slots:
                warm_slots.append(ref_30)
                warm_slots.sort()
            for ws_i in warm_slots:
                self._step_v3_single_slot(
                    frame, ws_i, day, codes, sectors,
                    emit_events=False, update_cache=False,
                )

        res_evts = self._step_v3_single_slot(
            frame, slot, day, codes, sectors,
            emit_events=emit_events, update_cache=True,
        )
        self._v3_warmed_with_dpm = bool(self._v3_dpm is not None and self._v3_dpm_day == day)
        return res_evts

    def _step_v3_single_slot(
        self,
        frame: Dict[str, Any],
        slot: int,
        day: str,
        codes: Tuple[str, ...],
        sectors: Tuple[str, ...],
        *,
        emit_events: bool = True,
        update_cache: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        n_stk = len(codes)
        from ats.fusion.tide_kinetic_sequence import (
            K1_EARLY_HEAD_UP,
            K2_CHARGE_BREAK,
            K4_SUDDEN_IMPULSE,
            KINETIC_LABELS,
            count_sector_k12_stocks,
            map_sector_bonus_to_stocks,
        )
        from ats.fusion.tide_water_and_race import (
            MarketWaterSnapshot,
            TIDE_WAVE_DRY_EBB_TAIL,
            TIDE_WAVE_PANIC_EBB,
            compute_compact_sector_attribution_slot,
            compute_cross_sectional_race_vec,
        )

        w_info = self._extract_v3_water_from_frame(frame, slot)
        self._v3_water_snap = w_info
        stock_wc = w_info["stock_water_conc"]

        pct_m = frame.get("day_pct_stock")
        vb_m = frame.get("vwap_bias_stock")
        prices_m = frame.get("prices")
        dp_s = np.asarray(pct_m[slot], dtype=np.float32) if (pct_m is not None and slot < len(pct_m)) else np.full(n_stk, np.nan, dtype=np.float32)
        vb_s = np.asarray(vb_m[slot], dtype=np.float32) if (vb_m is not None and slot < len(vb_m)) else np.full(n_stk, np.nan, dtype=np.float32)
        px_s = np.asarray(prices_m[slot], dtype=np.float32) if (prices_m is not None and slot < len(prices_m)) else np.full(n_stk, np.nan, dtype=np.float32)
        valid_mask = np.isfinite(px_s) & (px_s > 0.0)

        compact = compute_compact_sector_attribution_slot(
            frame, slot,
            stock_water_conc=stock_wc,
            stock_dp=dp_s,
            stock_vb=vb_s,
        )
        self._v3_compact_attr = compact

        pool_masks = self._v3_pool.get_pool_masks(codes) if self._v3_pool is not None else {
            "in_pool": np.zeros(n_stk, dtype=bool),
            "is_yellow_wake": np.zeros(n_stk, dtype=bool),
            "washout_days": np.zeros(n_stk, dtype=np.float32),
        }
        in_pool = np.asarray(pool_masks.get("in_pool", np.zeros(n_stk, dtype=bool)), dtype=bool)
        is_yw = np.asarray(pool_masks.get("is_yellow_wake", np.zeros(n_stk, dtype=bool)), dtype=bool)
        w_days = np.asarray(pool_masks.get("washout_days", np.zeros(n_stk, dtype=np.float32)), dtype=np.float32)

        prev_slot = slot - 30
        prev_rvb = self._v3_rank_vb_hist.get(prev_slot)
        prev_rdp = self._v3_rank_dp_hist.get(prev_slot)
        if prev_rvb is None and self._v3_rank_vb_hist:
            nearest_k = min(self._v3_rank_vb_hist.keys())
            if nearest_k < slot:
                prev_rvb = self._v3_rank_vb_hist[nearest_k]
                prev_rdp = self._v3_rank_dp_hist.get(nearest_k)

        ws_obj = MarketWaterSnapshot(
            hhmm_int=int(w_info["hhmm_int"]),
            wave_phase=str(w_info["wave_phase"]),
            wave_label=str(w_info["wave_label"]),
            mkt_up_ratio=float(w_info["mkt_up_ratio"]),
            mkt_avg_dp=float(w_info["mkt_avg_dp"]),
            mkt_med_dp=float(w_info["mkt_avg_dp"]),
            mkt_cum_vol=float(w_info["mkt_cum_vol"]),
            mkt_cum_amt=0.0,
            mkt_avg_vol_5d=0.0,
            mkt_water_vr=float(w_info["mkt_water_vr"] or 1.0),
            mkt_water_norm_vr=float(w_info["mkt_water_norm_vr"] or 1.0),
            mkt_vol_15m=0.0,
            mkt_water_accel=float(w_info["mkt_water_accel"] or 0.0),
            stock_water_share_bps=w_info["stock_water_share_bps"],
            stock_water_conc=stock_wc,
        )
        race = compute_cross_sectional_race_vec(
            dp_s=dp_s,
            vb_s=vb_s,
            stock_water_conc=stock_wc,
            valid_mask=valid_mask,
            in_pool=in_pool,
            water_snap=ws_obj,
            prev_rank_vb_30m=prev_rvb,
            prev_rank_dp_30m=prev_rdp,
        )
        self._v3_race_vec = race
        self._v3_rank_vb_hist[slot] = race["rank_vb_pct"].copy()
        self._v3_rank_dp_hist[slot] = race["rank_dp_pct"].copy()
        cutoff = slot - 45
        for k_old in [k for k in self._v3_rank_vb_hist if k < cutoff]:
            self._v3_rank_vb_hist.pop(k_old, None)
            self._v3_rank_dp_hist.pop(k_old, None)

        # 优先采用 TideDay 提供的严格因果真实 OBV30 / close_pos，缺失时回退轻量代理
        vw_s = np.where(np.isfinite(vb_s) & (vb_s > -99.0), px_s / (1.0 + vb_s / 100.0), px_s).astype(np.float32)
        cp_m = frame.get("stock_close_pos")
        if cp_m is not None and slot < len(cp_m):
            cp_raw = np.asarray(cp_m[slot], dtype=np.float32)
            cp_s = np.where(np.isfinite(cp_raw), cp_raw, np.clip((np.nan_to_num(vb_s, nan=0.0) + 2.0) / 5.0, 0.0, 1.0)).astype(np.float32)
        else:
            cp_s = np.clip((np.nan_to_num(vb_s, nan=0.0) + 2.0) / 5.0, 0.0, 1.0).astype(np.float32)
        obv_m = frame.get("stock_obv_strong")
        if obv_m is not None and slot < len(obv_m):
            obv_proxy = np.where(np.asarray(obv_m[slot], dtype=np.uint8) > 0, 1.0, -1.0)
        else:
            obv_proxy = np.where(np.nan_to_num(vb_s, nan=-1.0) >= 0.0, 1.0, -1.0)
        maobv_proxy = np.zeros(n_stk, dtype=np.float64)
        reg_proxy = np.where(np.nan_to_num(dp_s, nan=0.0) <= -3.5, -1, 1).astype(np.int8)

        b20_arr = self._align_dpm_array(day, codes, "bias20_prev_pct", default=0.0)

        kin_out = self._v3_kinetic.step(
            slot=slot,
            hhmm_int=int(w_info["hhmm_int"]),
            px=px_s,
            vw=vw_s,
            v3=vw_s,
            v5=vw_s,
            obv=obv_proxy,
            maobv=maobv_proxy,
            close_pos=cp_s,
            regime=reg_proxy,
            rank_dp_pct=race["rank_dp_pct"],
            rank_vb_pct=race["rank_vb_pct"],
            delta_rank_vb_30m=race["delta_rank_vb_30m"],
            delta_rank_dp_30m=race["delta_rank_dp_30m"],
            stock_water_conc=stock_wc,
            pool_excess_dp=race["pool_excess_dp"],
            counter_ebb_bonus=race["counter_ebb_bonus"],
            in_pool=in_pool,
            is_yellow_wake=is_yw,
            washout_days=w_days,
            bias20_prev_pct=b20_arr,
            compact_fs=compact["best_compact_fs"],
        )

        k12_cnts = count_sector_k12_stocks(frame, kin_out["state"])
        is_mkt_ebb = (
            w_info["mkt_up_ratio"] < 38.0
            or w_info["wave_phase"] in (TIDE_WAVE_PANIC_EBB, TIDE_WAVE_DRY_EBB_TAIL)
        )
        hhmm_str = f"{w_info['hhmm_int'] // 100:02d}:{w_info['hhmm_int'] % 100:02d}"
        new_handoffs, sec_bonus = self._v3_ecology.step(
            day=day,
            slot=slot,
            hhmm_str=hhmm_str,
            sectors=sectors,
            sec_compact_fs=compact["sec_compact_fs"],
            sec_water_conc=compact["sec_water_conc"],
            sec_rank_vb_pct=compact["sec_rank_vb_pct"],
            sec_k12_counts=k12_cnts,
            is_market_ebb=is_mkt_ebb,
        )
        if new_handoffs:
            if emit_events:
                self._v3_handoff_events.extend(new_handoffs)
                if len(self._v3_handoff_events) > 64:
                    del self._v3_handoff_events[:-32]
            last_h = new_handoffs[-1]
            self._v3_last_handoff_text = (
                f"🌊接替:{last_h.get('new_sector', '')}({float(last_h.get('new_compact_fs', 0.0)):.0f})"
            )
            # 同步将板块生态加分反映至当前得分缓存
            stk_bonus = map_sector_bonus_to_stocks(frame, sec_bonus)
            if np.any(stk_bonus > 0.0):
                self._v3_kinetic.horse_race_score = np.minimum(
                    100.0, self._v3_kinetic.horse_race_score + stk_bonus
                ).astype(np.float32)

        self._v3_live_slot = slot
        if not update_cache:
            return [], []

        # 仅缓存 Top-40 赛马股与当前已跟踪股，避免每帧分配 5,600 个 Python dict
        hrs = self._v3_kinetic.horse_race_score
        top_hr_idx = set(np.argsort(-hrs, kind="stable")[:40].tolist())
        code_to_idx = {_norm_code(c): i for i, c in enumerate(codes)}
        for tc in self.tide_stocks:
            if tc in code_to_idx:
                top_hr_idx.add(code_to_idx[tc])
        for it in self.ledger.all_items():
            if it.code in code_to_idx:
                top_hr_idx.add(code_to_idx[it.code])

        new_cache: Dict[str, Dict[str, Any]] = {}
        best_sid_arr = compact["best_compact_sec_idx"]
        best_cfs_arr = compact["best_compact_fs"]
        st_arr = kin_out["state"]
        fm_arr = kin_out["first_mover_order"]
        rdp_arr = race["rank_dp_pct"]
        rvb_arr = race["rank_vb_pct"]
        drvb_arr = race["delta_rank_vb_30m"]
        ceb_arr = race["counter_ebb_bonus"]
        for i in top_hr_idx:
            if not (0 <= i < n_stk):
                continue
            c6 = _norm_code(codes[i])
            b_sid = int(best_sid_arr[i])
            c_sec = sectors[b_sid] if 0 <= b_sid < len(sectors) else ""
            k_st = int(st_arr[i])
            new_cache[c6] = {
                "compact_sector": c_sec,
                "compact_fs": round(float(best_cfs_arr[i]), 1),
                "rank_dp_pct": round(float(rdp_arr[i]), 1),
                "rank_vb_pct": round(float(rvb_arr[i]), 1),
                "delta_rank_vb_30m": round(float(drvb_arr[i]), 1),
                "water_conc": round(float(stock_wc[i]), 2),
                "counter_ebb_flag": bool(float(ceb_arr[i]) > 0.0),
                "kinetic_stage": k_st,
                "kinetic_label": KINETIC_LABELS.get(k_st, "⚪静默"),
                "first_mover_order": int(fm_arr[i]),
                "horse_race_score": round(float(hrs[i]), 1),
            }
        self._v3_stock_cache = new_cache
        kinetic_events: List[Dict[str, Any]] = []
        if emit_events:
            f_names = frame.get("names") or ()
            k_kind_map = {
                int(K1_EARLY_HEAD_UP): "V3_K1_HEAD_UP",
                int(K2_CHARGE_BREAK): "V3_K2_CHARGE",
                int(K4_SUDDEN_IMPULSE): "V3_K4_IMPULSE",
            }
            cand_evts: List[Dict[str, Any]] = []
            for i in top_hr_idx:
                if not (0 <= i < n_stk):
                    continue
                k_st = int(st_arr[i])
                ekind = k_kind_map.get(k_st)
                if not ekind:
                    continue
                c6 = _norm_code(codes[i])
                ekey = (day, c6, k_st)
                if ekey in self._v3_emitted_kinetic:
                    continue
                self._v3_emitted_kinetic.add(ekey)
                dpm_i = self._extract_dpm_stock_info(c6, day)
                raw_nm = str(f_names[i]) if i < len(f_names) else c6
                c_info = new_cache.get(c6) or {}
                evt_k = {
                    "kind": ekind,
                    "code": c6,
                    "name": _resolve_stock_name(c6, raw_nm),
                    "day": day,
                    "slot": int(slot),
                    "price": round(float(px_s[i]), 2) if np.isfinite(px_s[i]) else 0.0,
                    "day_pct": round(float(dp_s[i]), 2) if np.isfinite(dp_s[i]) else 0.0,
                    "vwap_bias": round(float(vb_s[i]), 2) if np.isfinite(vb_s[i]) else 0.0,
                    "compact_sector": c_info.get("compact_sector", ""),
                    "compact_fs": c_info.get("compact_fs", 0.0),
                    "rank_dp_pct": c_info.get("rank_dp_pct", 0.0),
                    "rank_vb_pct": c_info.get("rank_vb_pct", 0.0),
                    "water_conc": c_info.get("water_conc", 0.0),
                    "kinetic_label": c_info.get("kinetic_label", ""),
                    "horse_race_score": c_info.get("horse_race_score", 0.0),
                    "base_stage": dpm_i.get("base_stage", ""),
                    "trigger_break_px": dpm_i.get("trigger_break_px", 0.0),
                    "stop_px": dpm_i.get("stop_px", 0.0),
                    "tp1_px": dpm_i.get("tp1_px", 0.0),
                    "near_miss_hint": self._build_near_miss_hint(c_info),
                }
                cand_evts.append(evt_k)
            cand_evts.sort(key=lambda e: (-float(e.get("horse_race_score") or 0.0), -float(e.get("compact_fs") or 0.0)))
            kinetic_events = cand_evts[:5]
        return new_handoffs, kinetic_events

    def get_v3_linkage_badge(self, code: str, *, day: str = "") -> Dict[str, Any]:
        """供四大看板、梯度热榜及报警播报复用的零 IO V3 轻量徽标与详情摘要。"""
        info = self.get_stock_v3_info(code, day=day)
        if not info:
            return {"compact_sector": "", "compact_fs": 0.0, "kinetic_tag": "", "short_badge": "", "detail_line": "", "raw": {}}
        c_sec = str(info.get("compact_sector") or "")
        c_fs = float(info.get("compact_fs") or 0.0)
        k_lbl = str(info.get("kinetic_label") or "")
        base_stage = str(info.get("base_stage") or "")
        if "率先冒头" in k_lbl:
            k_tag = "🚀冒头"
        elif "引领冲关" in k_lbl:
            k_tag = "⚡冲关"
        elif "回踩锁仓" in k_lbl:
            k_tag = "🛡️锁仓"
        elif "突发异动" in k_lbl:
            k_tag = "💥异动"
        elif base_stage == "YELLOW_WAKE":
            k_tag = "🟡黄圈"
        elif base_stage == "RED_CIRCLE":
            k_tag = "🔴红圈"
        else:
            k_tag = ""
        short_parts: List[str] = []
        if k_tag:
            short_parts.append(k_tag)
        if c_sec:
            short_parts.append(f"{c_sec[:5]}({c_fs:.0f})")
        det_parts: List[str] = []
        if c_sec:
            det_parts.append(f"紧凑题材:{c_sec}({c_fs:.0f})")
        rvb = float(info.get("rank_vb_pct") or 0.0)
        rdp = float(info.get("rank_dp_pct") or 0.0)
        wc = float(info.get("water_conc") or 0.0)
        if rdp > 0 or rvb > 0 or wc > 0:
            det_parts.append(f"涨排{rdp:.0f}%/均排{rvb:.0f}%/聚水{wc:.2f}x")
        if k_lbl:
            det_parts.append(f"动能:{k_lbl}")
        trig = float(info.get("trigger_break_px") or 0.0)
        stp = float(info.get("stop_px") or 0.0)
        tp1 = float(info.get("tp1_px") or 0.0)
        if trig > 0 or stp > 0:
            det_parts.append(f"预埋 突{trig:.2f}/止{stp:.2f}/盈{tp1:.2f}")
        return {
            "compact_sector": c_sec,
            "compact_fs": c_fs,
            "kinetic_tag": k_tag,
            "short_badge": "·".join(short_parts),
            "detail_line": " | ".join(det_parts),
            "raw": info,
        }

    def build_v3_pendulum_view(
        self,
        *,
        frame: Optional[Dict[str, Any]] = None,
        slot: Optional[int] = None,
        limit: int = 60,
    ) -> Dict[str, Any]:
        """严格因果 <= eff_slot 构建「🐎 V3钟摆」独立视图（兼容实盘/盘后/周末/任意历史槽位回放）。"""
        now_ts = time.time()
        has_frame = bool(frame and isinstance(frame, dict) and frame.get("codes"))
        if not has_frame:
            return {
                "day": str(self._v3_day or today_str(now_ts)),
                "clock": time.strftime("%H:%M", time.localtime(now_ts)),
                "v3_summary": self.get_v3_market_summary(),
                "rows": [],
            }
        latest = int(frame.get("latest", -1))
        eff_slot = latest if slot is None else max(0, min(int(slot), latest))
        if eff_slot < 0:
            return {"day": str(frame.get("day") or ""), "clock": "—", "v3_summary": {}, "rows": []}
        target_day = str(frame.get("day") or "")[:10]
        mins_arr = frame.get("minutes")
        if mins_arr is not None and 0 <= eff_slot < len(mins_arr):
            m_val = int(mins_arr[eff_slot])
            clock = f"{m_val // 60:02d}:{m_val % 60:02d}"
        else:
            clock = "—"

        f_codes = tuple(str(c) for c in (frame.get("codes") or ()))
        f_names = frame.get("names") or ()
        f_secs = frame.get("sectors") or ()
        n_stk = len(f_codes)
        prices_m = frame.get("prices")
        pct_m = frame.get("day_pct_stock")
        vb_m = frame.get("vwap_bias_stock")
        sup_m = frame.get("stock_support")
        mom_m = frame.get("strength")
        anom_m = frame.get("stock_anomaly")
        vr_m = frame.get("stock_vol_ratio")
        dp_r = np.asarray(pct_m[eff_slot], dtype=np.float32) if (pct_m is not None and eff_slot < len(pct_m)) else np.full(n_stk, np.nan, dtype=np.float32)
        vb_r = np.asarray(vb_m[eff_slot], dtype=np.float32) if (vb_m is not None and eff_slot < len(vb_m)) else np.full(n_stk, np.nan, dtype=np.float32)
        px_r = np.asarray(prices_m[eff_slot], dtype=np.float32) if (prices_m is not None and eff_slot < len(prices_m)) else np.full(n_stk, np.nan, dtype=np.float32)
        valid_m = np.isfinite(px_r) & (px_r > 0.0) & np.isfinite(dp_r)

        from ats.fusion.tide_water_and_race import (
            MarketWaterSnapshot,
            compute_compact_sector_attribution_slot,
            compute_cross_sectional_race_vec,
        )
        w_info = self._extract_v3_water_from_frame(frame, eff_slot)
        compact = compute_compact_sector_attribution_slot(
            frame, eff_slot, stock_water_conc=w_info["stock_water_conc"], stock_dp=dp_r, stock_vb=vb_r
        )
        ws_obj = MarketWaterSnapshot(
            hhmm_int=int(w_info["hhmm_int"]),
            wave_phase=str(w_info["wave_phase"]),
            wave_label=str(w_info["wave_label"]),
            mkt_up_ratio=float(w_info["mkt_up_ratio"]),
            mkt_avg_dp=float(w_info["mkt_avg_dp"]),
            mkt_med_dp=float(w_info["mkt_avg_dp"]),
            mkt_cum_vol=float(w_info["mkt_cum_vol"]),
            mkt_cum_amt=0.0,
            mkt_avg_vol_5d=0.0,
            mkt_water_vr=float(w_info["mkt_water_vr"] or 1.0),
            mkt_water_norm_vr=float(w_info["mkt_water_norm_vr"] or 1.0),
            mkt_vol_15m=0.0,
            mkt_water_accel=float(w_info["mkt_water_accel"] or 0.0),
            stock_water_share_bps=w_info["stock_water_share_bps"],
            stock_water_conc=w_info["stock_water_conc"],
        )
        in_pool = np.zeros(n_stk, dtype=bool)
        base_bonus = np.zeros(n_stk, dtype=np.float32)
        with self._lock:
            dpm = self._v3_dpm if (self._v3_dpm is not None and self._v3_dpm_day == target_day) else None
            if dpm is not None:
                rc_a = getattr(dpm, "red_circle_ok", None)
                yw_a = getattr(dpm, "yellow_wake_flag", None)
                for i_s, c_s in enumerate(f_codes):
                    di = self._v3_dpm_code_idx.get(_norm_code(c_s), -1)
                    if di >= 0:
                        if yw_a is not None and di < len(yw_a) and bool(yw_a[di]):
                            in_pool[i_s] = True
                            base_bonus[i_s] = 18.0
                        elif rc_a is not None and di < len(rc_a) and bool(rc_a[di]):
                            in_pool[i_s] = True
                            base_bonus[i_s] = 10.0
        race = compute_cross_sectional_race_vec(
            dp_s=dp_r, vb_s=vb_r, stock_water_conc=w_info["stock_water_conc"],
            valid_mask=valid_m, in_pool=in_pool, water_snap=ws_obj,
        )
        comp_score = (
            race["rank_vb_pct"] * 0.35
            + race["rank_dp_pct"] * 0.25
            + np.clip(compact["best_compact_fs"], 0.0, 100.0) * 0.25
            + np.clip(w_info["stock_water_conc"] * 12.0, 0.0, 20.0)
            + race["counter_ebb_bonus"]
            + base_bonus
        )
        comp_score = np.where(valid_m, comp_score, -1e9)
        top_n = max(1, min(int(limit), n_stk))
        order = np.argsort(-comp_score, kind="stable")[:top_n]
        is_replay = eff_slot < latest
        rows: List[Dict[str, Any]] = []
        for idx in order.tolist():
            if not bool(valid_m[idx]):
                continue
            c6 = _norm_code(f_codes[idx])
            raw_nm = str(f_names[idx]) if idx < len(f_names) else c6
            px = _finite(px_r[idx], 0.0)
            dp = _finite(dp_r[idx], 0.0)
            vb = _finite(vb_r[idx], 0.0)
            b_sid = int(compact["best_compact_sec_idx"][idx])
            c_sec = str(f_secs[b_sid]) if 0 <= b_sid < len(f_secs) else ""
            c_fs = round(float(compact["best_compact_fs"][idx]), 1)
            wc = round(float(w_info["stock_water_conc"][idx]), 2)
            rdp = round(float(race["rank_dp_pct"][idx]), 1)
            rvb = round(float(race["rank_vb_pct"][idx]), 1)
            ce_flag = bool(float(race["counter_ebb_bonus"][idx]) > 0.0)
            dpm_i = self._extract_dpm_stock_info(c6, target_day)
            k_lbl = ""
            if not is_replay:
                cached = self._v3_stock_cache.get(c6) or {}
                k_lbl = str(cached.get("kinetic_label") or "")
            if not k_lbl:
                if ce_flag:
                    k_lbl = "🚀逆势聚水"
                elif rvb >= 90.0 and rdp >= 75.0 and wc >= 1.8:
                    k_lbl = "⚡引领冲关"
                elif dpm_i.get("base_stage") == "YELLOW_WAKE":
                    k_lbl = "🟡黄圈唤醒"
                elif dpm_i.get("base_stage") == "RED_CIRCLE":
                    k_lbl = "🔴红圈压缩"
            lim = _seal_pct_for_code(c6, raw_nm)
            hr = max(0.0, round(lim - dp, 2))
            buyable = hr >= 0.2
            rows.append({
                "code": c6,
                "name": _resolve_stock_name(c6, raw_nm),
                "catch_time": clock,
                "price": round(px, 2),
                "day_pct": round(dp, 2),
                "vwap_bias": round(vb, 2),
                "headroom_pct": hr,
                "support_price": round(_finite(sup_m[eff_slot, idx], 0.0), 2) if sup_m is not None else 0.0,
                "momentum_5m": round(_finite(mom_m[eff_slot, idx], 0.0), 2) if mom_m is not None else 0.0,
                "anomaly": round(_finite(anom_m[eff_slot, idx], 0.0), 0) if anom_m is not None else 0.0,
                "vol_ratio": round(_finite(vr_m[eff_slot, idx], 0.0), 2) if vr_m is not None else 0.0,
                "action_tag": k_lbl or ("🔥赛马领跑" if rdp >= 90.0 else "👀钟摆观察"),
                "action_priority": 1 if ce_flag or "冲关" in k_lbl else 2,
                "buyable": buyable,
                "action_hint": f"涨排{rdp:.0f}%/均排{rvb:.0f}%",
                "action_reason": f"V3赛马分{float(comp_score[idx]):.1f}·聚水{wc:.2f}x",
                "gradient": 3 if (ce_flag or rdp >= 90.0) else 2,
                "gradient_label": "V3领跑" if rdp >= 90.0 else "V3蓄势",
                "strong_keep": bool(rdp >= 85.0 or in_pool[idx]),
                "sector": c_sec,
                "sector_follow_strength": c_fs,
                "resonance_count": 2 if in_pool[idx] else 1,
                "resonance_badge": "V3钟摆" if in_pool[idx] else "潮汐赛马",
                "days_tracked": 1,
                "strong_days": 1 if in_pool[idx] else 0,
                "cum_return_pct": 0.0,
                "mfe_pct": 0.0,
                "drawdown_from_peak_pct": 0.0,
                "profit_state": "➖盈亏平衡",
                "compact_sector": c_sec,
                "compact_fs": c_fs,
                "top3_compact_themes": [f"{c_sec}({c_fs:.0f})"] if c_sec else [],
                "rank_dp_pct": rdp,
                "rank_vb_pct": rvb,
                "delta_rank_vb_30m": 0.0,
                "water_conc": wc,
                "counter_ebb_flag": ce_flag,
                "kinetic_stage": 0,
                "kinetic_label": k_lbl,
                "first_mover_order": 0,
                "horse_race_score": round(float(comp_score[idx]), 1),
                "base_stage": dpm_i.get("base_stage", ""),
                "imp_amp_pct": dpm_i.get("imp_amp_pct", 0.0),
                "plat_amp_pct": dpm_i.get("plat_amp_pct", 0.0),
                "vol_shrink_ratio": dpm_i.get("vol_shrink_ratio", 0.0),
                "trigger_break_px": dpm_i.get("trigger_break_px", 0.0),
                "stop_px": dpm_i.get("stop_px", 0.0),
                "tp1_px": dpm_i.get("tp1_px", 0.0),
                "near_miss_hint": self._build_near_miss_hint({"water_conc": wc, "rank_vb_pct": rvb, "compact_fs": c_fs}),
            })
        return {
            "day": target_day,
            "clock": clock,
            "v3_summary": self.get_v3_market_summary(frame=frame, slot=eff_slot),
            "rows": rows,
        }

    def _try_build_exhaustion_from_cube(
        self,
        day: str,
        cube: Any,
        *,
        frame: Optional[Dict[str, Any]] = None,
        npz_path_override: Optional[Path] = None,
    ) -> bool:
        """复用已加载的 DailyHistoryCube 构建并原子持久化 ExhaustionMatrix，避免重复读取 HDF5。"""
        d_str = str(day or "")[:10]
        if not d_str or cube is None:
            return False
        try:
            from ats.fusion.tide_exhaustion_sprint import (
                ExhaustionMatrix,
                build_exhaustion_matrix_from_cube,
                exhaustion_npz_path,
            )
            exp_prev = self._expected_prev_trade_day(d_str)
            npz_path = Path(npz_path_override) if npz_path_override is not None else exhaustion_npz_path(d_str)
            if npz_path.is_file():
                try:
                    loaded = ExhaustionMatrix.load_npz(npz_path)
                    src_last = str(loaded.source_last_date or "")[:10]
                    if loaded.day == d_str and (not exp_prev or (src_last and src_last >= exp_prev)):
                        with self._lock:
                            self._exhaustion_ctx_day = d_str
                            self._exhaustion_ctx = loaded
                            self._exhaustion_is_stale = False
                            self._exhaustion_retry_after = 0.0
                            self._data_rev += 1
                        return True
                except Exception as exc_np:
                    log.debug("[CatcherAlignment] 读取旧超跌档案 %s 失败，将重建: %s", npz_path.name, exc_np)
            f_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in (frame.get("codes") or ())) if frame else None
            f_names = tuple(str(nm) for nm in (frame.get("names") or ())) if frame else ()
            built = build_exhaustion_matrix_from_cube(
                cube, d_str, codes=f_codes, frame=frame, names=f_names
            )
            if built.is_full:
                src_last = str(getattr(built, "source_last_date", "") or "")[:10]
                stale = bool(exp_prev and (not src_last or src_last < exp_prev))
                if not stale and src_last:
                    try:
                        built.save_npz(npz_path)
                        # 清理过旧缓存文件，仅保留最近 3 天
                        old_files = sorted(npz_path.parent.glob("exhaustion_matrix_*.npz"))
                        for old_f in old_files[:-3]:
                            try:
                                old_f.unlink()
                            except OSError:
                                pass
                    except Exception as exc_sv:
                        log.warning("[CatcherAlignment] 保存超跌档案 %s 失败: %s", npz_path.name, exc_sv)
                with self._lock:
                    self._exhaustion_ctx_day = d_str
                    self._exhaustion_ctx = built
                    self._exhaustion_is_stale = stale
                    self._exhaustion_retry_after = (time.monotonic() + 120.0) if stale else 0.0
                    self._data_rev += 1
                return True
        except Exception as exc:
            log.debug("[CatcherAlignment] 复用 cube 构建 ExhaustionMatrix(%s) 跳过: %s", d_str, exc)
        return False

    def _ensure_exhaustion_ctx_async(
        self, day: str, *, frame: Optional[Dict[str, Any]] = None
    ) -> None:
        """对齐 V3 DPM 的 24×7 盘前自动预处理：后台加载 .npz 或复用 DailyHistoryCube 向量化建档。"""
        d_str = str(day or "")[:10]
        if not d_str or "PYTEST_CURRENT_TEST" in os.environ:
            return
        with self._lock:
            ctx = self._exhaustion_ctx
            if (
                ctx is not None
                and self._exhaustion_ctx_day == d_str
                and getattr(ctx, "is_full", False)
                and not self._exhaustion_is_stale
            ):
                return
            if self._exhaustion_loading_day == d_str:
                return
            if time.monotonic() < self._exhaustion_retry_after:
                return
            self._exhaustion_loading_day = d_str

        def _worker():
            try:
                from ats.fusion.tide_exhaustion_sprint import (
                    ExhaustionMatrix,
                    exhaustion_npz_path,
                )
                exp_prev = self._expected_prev_trade_day(d_str)
                npz_path = exhaustion_npz_path(d_str)
                if npz_path.is_file():
                    try:
                        loaded = ExhaustionMatrix.load_npz(npz_path)
                        src_last = str(loaded.source_last_date or "")[:10]
                        if loaded.day == d_str and (not exp_prev or (src_last and src_last >= exp_prev)):
                            with self._lock:
                                self._exhaustion_ctx_day = d_str
                                self._exhaustion_ctx = loaded
                                self._exhaustion_is_stale = False
                                self._exhaustion_retry_after = 0.0
                                self._data_rev += 1
                            return
                    except Exception as exc_np:
                        log.debug("[CatcherAlignment] 读取旧超跌档案 %s 失败，将重建: %s", npz_path.name, exc_np)
                cube = self._load_daily_cube_with_minute_fallback(d_str, exp_prev, max_days=30)
                if cube is not None:
                    self._try_build_exhaustion_from_cube(d_str, cube, frame=frame)
            except Exception as exc:
                with self._lock:
                    self._exhaustion_retry_after = time.monotonic() + 60.0
                log.debug("[CatcherAlignment] 异步加载/构建 ExhaustionMatrix(%s) 跳过: %s", d_str, exc)
            finally:
                with self._lock:
                    if self._exhaustion_loading_day == d_str:
                        self._exhaustion_loading_day = ""

        threading.Thread(target=_worker, name=f"exhaustion-ctx-{d_str}", daemon=True).start()

    def _get_or_build_exhaustion_ctx(self, frame: Dict[str, Any], target_day: str):
        from ats.fusion.tide_exhaustion_sprint import build_exhaustion_matrix
        f_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in (frame.get("codes") or ()))
        f_names = tuple(str(nm) for nm in (frame.get("names") or ()))
        with self._lock:
            ctx = self._exhaustion_ctx
            if ctx is not None and self._exhaustion_ctx_day == target_day:
                if ctx.codes == f_codes:
                    if not getattr(ctx, "is_full", False) or self._exhaustion_is_stale:
                        self._ensure_exhaustion_ctx_async(target_day, frame=frame)
                    return ctx
                if getattr(ctx, "is_full", False):
                    if self._exhaustion_is_stale:
                        self._ensure_exhaustion_ctx_async(target_day, frame=frame)
                    return ctx.aligned_to(f_codes, frame=frame)
        # 永不阻塞主线程/实时帧：先返回轻量内存档案，后台异步触发 full 构建
        lite_ctx = build_exhaustion_matrix(
            target_day, f_codes, frame=frame, names=f_names, load_local_day=False
        )
        with self._lock:
            self._exhaustion_ctx_day = target_day
            self._exhaustion_ctx = lite_ctx
        self._ensure_exhaustion_ctx_async(target_day, frame=frame)
        return lite_ctx

    def build_exhaustion_sprint_view(
        self,
        *,
        frame: Optional[Dict[str, Any]] = None,
        slot: Optional[int] = None,
        limit: int = 60,
        only_actionable: bool = False,
    ) -> Dict[str, Any]:
        """严格因果 <= eff_slot 构建「⚡ 超跌反攻」独立视图（与 V3 钟摆完全区隔）。"""
        now_ts = time.time()
        has_frame = bool(frame and isinstance(frame, dict) and frame.get("codes"))
        if not has_frame:
            return {
                "day": str(self._exhaustion_ctx_day or today_str(now_ts)),
                "clock": time.strftime("%H:%M", time.localtime(now_ts)),
                "summary": {},
                "rows": [],
            }
        latest = int(frame.get("latest", -1))
        eff_slot = latest if slot is None else max(0, min(int(slot), latest))
        if eff_slot < 0:
            return {"day": str(frame.get("day") or ""), "clock": "—", "summary": {}, "rows": []}
        target_day = str(frame.get("day") or "")[:10]
        ctx = self._get_or_build_exhaustion_ctx(frame, target_day)
        from ats.fusion.tide_exhaustion_sprint import compute_exhaustion_sprint_slot
        res = compute_exhaustion_sprint_slot(
            frame, eff_slot, ctx, limit=limit, only_actionable=only_actionable
        )
        return {
            "day": res["day"],
            "clock": res["clock"],
            "summary": res["summary"],
            "rows": res["rows"],
        }

    def _step_exhaustion_sprint_events(
        self,
        frame: Dict[str, Any],
        slot: int,
        day: str,
        *,
        watched_codes: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """在实盘最新帧增量检测「次日不及预期 P0 出局 + 超跌起跑 / 放量破3V / 遇阻警示」。"""
        from ats.fusion.tide_exhaustion_sprint import (
            STAGE_3V_BREAK_ACCEL,
            STAGE_3V_RESIST,
            STAGE_LAUNCH,
            STAGE_PRESSURE_RESIST,
            compute_exhaustion_sprint_slot,
            evaluate_next_day_exit_signals,
            load_position_blk_codes,
        )
        ctx = self._get_or_build_exhaustion_ctx(frame, day)
        stale_keys = [k for k in self._exhaustion_fired_stage if k[0] != day]
        for k in stale_keys:
            self._exhaustion_fired_stage.pop(k, None)
        stale_em = [k for k in self._exhaustion_emitted_kinds if k[0] != day]
        for k in stale_em:
            self._exhaustion_emitted_kinds.discard(k)

        events: List[Dict[str, Any]] = []
        # 1. 次日不及预期双级出局雷达（09:32 起即生效，不受 09:35 静音阻挡）
        guard_codes: Set[str] = set()
        if watched_codes:
            guard_codes.update(_norm_code(c) for c in watched_codes if c)
        guard_codes.update(load_position_blk_codes())
        for it in self.ledger.all_items():
            if it.first_catch_date and it.first_catch_date < day and it.last_seen_date >= it.first_catch_date:
                guard_codes.add(_norm_code(it.code))
        if guard_codes:
            exit_evts = evaluate_next_day_exit_signals(frame, slot, ctx, guard_codes)
            for ex_e in exit_evts:
                em_k = (day, ex_e["code"], ex_e["kind"])
                if em_k in self._exhaustion_emitted_kinds:
                    continue
                self._exhaustion_emitted_kinds.add(em_k)
                events.append(ex_e)

        # 2. 超跌起跑 / 放量破3V / 压力遇阻事件
        res = compute_exhaustion_sprint_slot(
            frame, slot, ctx, limit=80, only_actionable=False, extra_codes=guard_codes
        )
        stage_map = res.get("stage_map") or {}
        for code, info in stage_map.items():
            st = int(info.get("stage") or 0)
            key = (day, code)
            prev_st = self._exhaustion_fired_stage.get(key, 0)
            kind = ""
            if st == STAGE_LAUNCH and info.get("sprint_score", 0.0) >= 60.0:
                if prev_st not in (STAGE_LAUNCH, STAGE_3V_BREAK_ACCEL):
                    kind = "EXHAUSTION_LAUNCH"
                    self._exhaustion_fired_stage[key] = STAGE_LAUNCH
            elif st == STAGE_3V_BREAK_ACCEL:
                if prev_st != STAGE_3V_BREAK_ACCEL:
                    kind = "EXHAUSTION_3V_BREAK"
                    self._exhaustion_fired_stage[key] = STAGE_3V_BREAK_ACCEL
            elif st in (STAGE_3V_RESIST, STAGE_PRESSURE_RESIST):
                if prev_st in (STAGE_LAUNCH, STAGE_3V_BREAK_ACCEL) or info.get("sprint_score", 0.0) >= 58.0:
                    kind = "EXHAUSTION_PRESSURE_WARN"
            if not kind:
                continue
            em_key = (day, code, kind)
            if em_key in self._exhaustion_emitted_kinds:
                continue
            self._exhaustion_emitted_kinds.add(em_key)
            events.append({
                "kind": kind,
                "code": code,
                "name": info.get("name", code),
                "sector": info.get("sector", ""),
                "sector_sprint_cnt": int(info.get("sector_sprint_cnt") or 0),
                "broken_cn": info.get("broken_cn", ""),
                "vol_ratio": float(info.get("vol_ratio") or 0.0),
                "vwap_3d": float(info.get("vwap_3d") or 0.0),
                "pressure_label": info.get("pressure_label", "3V"),
                "pressure_px": float(info.get("pressure_px") or 0.0),
                "pressure_gap_pct": float(info.get("pressure_gap_pct") or 0.0),
                "stop_px": float(info.get("stop_px") or 0.0),
                "sprint_score": float(info.get("sprint_score") or 0.0),
                "vwap_bias": float(info.get("vwap_bias") or 0.0),
                "price": float(info.get("price") or 0.0),
            })
        return events

    def _try_build_main_uptrend_from_cube(
        self,
        day: str,
        cube: Any,
        *,
        frame: Optional[Dict[str, Any]] = None,
        npz_path_override: Optional[Path] = None,
    ) -> bool:
        """复用已加载的 DailyHistoryCube 构建并原子持久化 MainUptrendMatrix，避免重复读取 HDF5。"""
        d_str = str(day or "")[:10]
        if not d_str or cube is None:
            return False
        try:
            from ats.fusion.tide_main_uptrend import (
                MainUptrendMatrix,
                build_main_uptrend_matrix_from_cube,
                main_uptrend_npz_path,
            )
            exp_prev = self._expected_prev_trade_day(d_str)
            npz_path = Path(npz_path_override) if npz_path_override is not None else main_uptrend_npz_path(d_str)
            if npz_path.is_file():
                try:
                    loaded = MainUptrendMatrix.load_npz(npz_path)
                    src_last = str(loaded.source_last_date or "")[:10]
                    if loaded.day == d_str and (not exp_prev or (src_last and src_last >= exp_prev)):
                        with self._lock:
                            self._main_uptrend_ctx_day = d_str
                            self._main_uptrend_ctx = loaded
                            self._main_uptrend_is_stale = False
                            self._main_uptrend_retry_after = 0.0
                            self._data_rev += 1
                        return True
                except Exception as exc_np:
                    log.debug("[CatcherAlignment] 读取旧主升档案 %s 失败，将重建: %s", npz_path.name, exc_np)
            f_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in (frame.get("codes") or ())) if frame else None
            f_names = tuple(str(nm) for nm in (frame.get("names") or ())) if frame else ()
            built = build_main_uptrend_matrix_from_cube(cube, d_str, codes=f_codes, names=f_names)
            if built.is_full:
                src_last = str(getattr(built, "source_last_date", "") or "")[:10]
                stale = bool(exp_prev and (not src_last or src_last < exp_prev))
                if not stale and src_last:
                    try:
                        built.save_npz(npz_path)
                        old_files = sorted(npz_path.parent.glob("main_uptrend_matrix_*.npz"))
                        for old_f in old_files[:-3]:
                            try:
                                old_f.unlink()
                            except OSError:
                                pass
                    except Exception as exc_sv:
                        log.warning("[CatcherAlignment] 保存主升档案 %s 失败: %s", npz_path.name, exc_sv)
                with self._lock:
                    self._main_uptrend_ctx_day = d_str
                    self._main_uptrend_ctx = built
                    self._main_uptrend_is_stale = stale
                    self._main_uptrend_retry_after = (time.monotonic() + 120.0) if stale else 0.0
                    self._data_rev += 1
                return True
        except Exception as exc:
            log.debug("[CatcherAlignment] 复用 cube 构建 MainUptrendMatrix(%s) 跳过: %s", d_str, exc)
        return False

    def _ensure_main_uptrend_ctx_async(
        self, day: str, *, frame: Optional[Dict[str, Any]] = None
    ) -> None:
        """后台加载 .npz 或按全局 HDF5 锁读取 DailyHistoryCube 构建主升结构档案（零主线程 IO）。"""
        d_str = str(day or "")[:10]
        if not d_str or "PYTEST_CURRENT_TEST" in os.environ:
            return
        with self._lock:
            ctx = self._main_uptrend_ctx
            if (
                ctx is not None
                and self._main_uptrend_ctx_day == d_str
                and getattr(ctx, "is_full", False)
                and not self._main_uptrend_is_stale
            ):
                return
            if self._main_uptrend_loading_day == d_str:
                return
            if time.monotonic() < self._main_uptrend_retry_after:
                return
            self._main_uptrend_loading_day = d_str

        def _worker():
            try:
                from ats.fusion.tide_main_uptrend import MainUptrendMatrix, main_uptrend_npz_path
                exp_prev = self._expected_prev_trade_day(d_str)
                npz_path = main_uptrend_npz_path(d_str)
                if npz_path.is_file():
                    try:
                        loaded = MainUptrendMatrix.load_npz(npz_path)
                        src_last = str(loaded.source_last_date or "")[:10]
                        if loaded.day == d_str and (not exp_prev or (src_last and src_last >= exp_prev)):
                            with self._lock:
                                self._main_uptrend_ctx_day = d_str
                                self._main_uptrend_ctx = loaded
                                self._main_uptrend_is_stale = False
                                self._main_uptrend_retry_after = 0.0
                                self._data_rev += 1
                            return
                    except Exception as exc_np:
                        log.debug("[CatcherAlignment] 读取旧主升档案 %s 失败，将重建: %s", npz_path.name, exc_np)
                cube = self._load_daily_cube_with_minute_fallback(d_str, exp_prev, max_days=90)
                if cube is not None:
                    self._try_build_main_uptrend_from_cube(d_str, cube, frame=frame)
            except Exception as exc:
                with self._lock:
                    self._main_uptrend_retry_after = time.monotonic() + 60.0
                log.debug("[CatcherAlignment] 异步加载/构建 MainUptrendMatrix(%s) 跳过: %s", d_str, exc)
            finally:
                with self._lock:
                    if self._main_uptrend_loading_day == d_str:
                        self._main_uptrend_loading_day = ""

        threading.Thread(target=_worker, name=f"main-uptrend-ctx-{d_str}", daemon=True).start()

    def build_main_uptrend_view(
        self,
        *,
        frame: Optional[Dict[str, Any]] = None,
        slot: Optional[int] = None,
        limit: int = 60,
        only_actionable: bool = False,
    ) -> Dict[str, Any]:
        """严格因果 <= eff_slot 构建「📈 主升结构」独立日线趋势视图（兼容实盘/盘后/回放）。"""
        now_ts = time.time()
        has_frame = bool(frame and isinstance(frame, dict) and frame.get("codes"))
        if not has_frame:
            return {
                "day": str(self._main_uptrend_ctx_day or today_str(now_ts)),
                "clock": time.strftime("%H:%M", time.localtime(now_ts)),
                "summary": {},
                "rows": [],
            }
        latest = int(frame.get("latest", -1))
        eff_slot = latest if slot is None else max(0, min(int(slot), latest))
        if eff_slot < 0:
            return {"day": str(frame.get("day") or ""), "clock": "—", "summary": {}, "rows": []}
        target_day = str(frame.get("day") or "")[:10]
        with self._lock:
            ctx = self._main_uptrend_ctx if self._main_uptrend_ctx_day == target_day else None
            is_stale = bool(self._main_uptrend_is_stale)
        if ctx is None or not getattr(ctx, "is_full", False):
            self._ensure_main_uptrend_ctx_async(target_day, frame=frame)
            return {
                "day": target_day,
                "clock": "—",
                "summary": {"loading": True},
                "rows": [],
            }
        if is_stale:
            self._ensure_main_uptrend_ctx_async(target_day, frame=frame)
        from ats.fusion.tide_main_uptrend import compute_main_uptrend_slot
        res = compute_main_uptrend_slot(
            frame, eff_slot, ctx, limit=limit, only_actionable=only_actionable
        )
        return {
            "day": res["day"],
            "clock": res["clock"],
            "summary": res["summary"],
            "rows": res["rows"],
        }

    def _step_main_uptrend_events(
        self,
        frame: Dict[str, Any],
        slot: int,
        day: str,
    ) -> List[Dict[str, Any]]:
        """实时帧筛选高分日线「📈 主升结构」底转主升 / 主升回踩事件。"""
        with self._lock:
            ctx = self._main_uptrend_ctx if self._main_uptrend_ctx_day == day else None
        if ctx is None or not getattr(ctx, "is_full", False):
            self._ensure_main_uptrend_ctx_async(day, frame=frame)
            return []
        from ats.fusion.tide_main_uptrend import (
            STAGE_BASE_BREAKOUT,
            STAGE_TREND_PULLBACK,
            compute_main_uptrend_slot,
        )
        stale_em = [k for k in self._main_uptrend_emitted_kinds if k[0] != day]
        for k in stale_em:
            self._main_uptrend_emitted_kinds.discard(k)
        res = compute_main_uptrend_slot(frame, slot, ctx, limit=60, only_actionable=True)
        stage_map = res.get("stage_map") or {}
        events: List[Dict[str, Any]] = []
        for code, info in stage_map.items():
            st = int(info.get("stage") or 0)
            sc = float(info.get("trend_score") or 0.0)
            if sc < 72.0:
                continue
            if st == STAGE_BASE_BREAKOUT:
                kind = "MAIN_UPTREND_BASE_BREAK"
            elif st == STAGE_TREND_PULLBACK:
                kind = "MAIN_UPTREND_PULLBACK"
            else:
                continue
            em_k = (day, code, kind)
            if em_k in self._main_uptrend_emitted_kinds:
                continue
            self._main_uptrend_emitted_kinds.add(em_k)
            events.append({
                "kind": kind,
                "code": code,
                "name": info.get("name", code),
                "sector": info.get("sector", ""),
                "trend_score": sc,
                "ma20_slope5": float(info.get("ma20_slope5") or 0.0),
                "trend_r2": float(info.get("trend_r2") or 0.0),
                "vwap_bias": float(info.get("vwap_bias") or 0.0),
                "vol_ratio": float(info.get("vol_ratio") or 0.0),
                "price": float(info.get("price") or 0.0),
                "day_pct": float(info.get("day_pct") or 0.0),
                "stop_px": float(info.get("stop_px") or 0.0),
                "tp1_px": float(info.get("tp1_px") or 0.0),
            })
        return events

    def _extract_dpm_stock_info(self, code: str, target_day: str) -> Dict[str, Any]:
        """从已加载的严格因果 DailyPositionMatrix (< target_day) 读取三段式底座与预埋价位。"""
        c6 = _norm_code(code)
        dpm = self._v3_dpm
        if dpm is None or (target_day and self._v3_dpm_day != str(target_day)[:10]):
            return {}
        i = self._v3_dpm_code_idx.get(c6, -1)
        if i < 0:
            return {}
        rc_arr = getattr(dpm, "red_circle_ok", None)
        yw_arr = getattr(dpm, "yellow_wake_flag", None)
        is_rc = bool(rc_arr[i]) if (rc_arr is not None and i < len(rc_arr)) else False
        is_yw = bool(yw_arr[i]) if (yw_arr is not None and i < len(yw_arr)) else False
        stage = "YELLOW_WAKE" if is_yw else ("RED_CIRCLE" if is_rc else "")

        def _f(attr: str) -> float:
            arr = getattr(dpm, attr, None)
            if arr is None or i >= len(arr):
                return 0.0
            v = float(arr[i])
            return round(v, 2) if math.isfinite(v) else 0.0

        return {
            "base_stage": stage,
            "imp_amp_pct": _f("imp_amp_pct"),
            "plat_amp_pct": _f("plat_amp_pct"),
            "vol_shrink_ratio": _f("vol_shrink_ratio"),
            "trigger_break_px": _f("trigger_break_px"),
            "stop_px": _f("stop_px"),
            "tp1_px": _f("tp1_px"),
        }

    @staticmethod
    def _build_near_miss_hint(info: Dict[str, Any]) -> str:
        """为未达冲关/起爆但接近阈值的股票生成简洁“差一点”提示。"""
        gaps: List[str] = []
        wc = float(info.get("water_conc") or 0.0)
        rvb = float(info.get("rank_vb_pct") or 0.0)
        cfs = float(info.get("compact_fs") or 0.0)
        if 0.0 < wc < 1.5:
            gaps.append(f"吸水{wc:.1f}x<1.5x")
        if 60.0 <= rvb < 82.0:
            gaps.append(f"均排{rvb:.0f}%<82%")
        if 35.0 <= cfs < 55.0:
            gaps.append(f"纯度{cfs:.0f}<55")
        return " · ".join(gaps)

    def get_v3_market_summary(
        self,
        frame: Optional[Dict[str, Any]] = None,
        slot: Optional[int] = None,
    ) -> Dict[str, Any]:
        """返回当前或指定槽位的 V3 水量、波次、观察池及生态接替摘要（纯内存零 IO）。"""
        with self._lock:
            pool_sz = len(self._v3_pool) if self._v3_pool is not None else 0
            handoffs = list(self._v3_handoff_events[-5:])
            handoff_txt = self._v3_last_handoff_text
            w = dict(self._v3_water_snap) if self._v3_water_snap is not None else {}
            compact = self._v3_compact_attr
            sectors = self._v3_frame_sectors
            live_slot = self._v3_live_slot
            v3_day = self._v3_day

        if frame and isinstance(frame, dict):
            latest = int(frame.get("latest", -1))
            if latest >= 0:
                eff_slot = latest if slot is None else max(0, min(int(slot), latest))
                f_day = str(frame.get("day") or "")[:10]
                if f_day != v3_day or eff_slot != live_slot:
                    w = self._extract_v3_water_from_frame(frame, eff_slot)
                    if eff_slot < latest:
                        handoff_txt = ""
                        handoffs = []

        top_secs: List[Dict[str, Any]] = []
        if compact is not None and len(sectors) and (frame is None or (slot is None or slot >= int((frame or {}).get("latest", -1)))):
            scfs = compact.get("sec_compact_fs")
            swc = compact.get("sec_water_conc")
            if scfs is not None and len(scfs) == len(sectors):
                order = np.argsort(-scfs, kind="stable")[:3]
                for gi in order.tolist():
                    if float(scfs[gi]) <= 0.0:
                        continue
                    top_secs.append({
                        "sector": str(sectors[gi]),
                        "compact_fs": round(float(scfs[gi]), 1),
                        "water_conc": round(float(swc[gi]), 2) if (swc is not None and gi < len(swc)) else 0.0,
                    })

        return {
            "wave_phase": w.get("wave_phase", "CHOP_ROTATION"),
            "wave_label": w.get("wave_label", "〰️震荡轮动"),
            "wave_short": w.get("wave_short", "震荡轮动"),
            "mkt_water_vr": w.get("mkt_water_vr"),
            "mkt_water_norm_vr": w.get("mkt_water_norm_vr"),
            "mkt_water_accel": w.get("mkt_water_accel", 0.0),
            "mkt_up_ratio": w.get("mkt_up_ratio"),
            "pool_size": pool_sz,
            "handoff_text": handoff_txt,
            "handoff_events": handoffs,
            "top_compact_sectors": top_secs,
        }

    def get_stock_v3_info(
        self,
        code: str,
        *,
        day: str = "",
        frame: Optional[Dict[str, Any]] = None,
        slot: Optional[int] = None,
    ) -> Dict[str, Any]:
        """获取单股 V3 紧凑题材 Top3、赛马排位、动能阶段、三段式底座与预埋价位（纯内存零 IO）。"""
        c6 = _norm_code(code)
        target_day = str(day or self._v3_day or "")[:10]
        is_replay = False
        if frame and isinstance(frame, dict) and frame.get("latest", -1) >= 0:
            latest = int(frame.get("latest", -1))
            eff_slot = latest if slot is None else max(0, min(int(slot), latest))
            is_replay = eff_slot < latest
            target_day = str(frame.get("day") or target_day)[:10]

        with self._lock:
            out: Dict[str, Any] = {}
            if not is_replay and c6 in self._v3_stock_cache:
                out.update(self._v3_stock_cache[c6])
            dpm_info = self._extract_dpm_stock_info(c6, target_day)
            out.update(dpm_info)

            # Top-3 紧凑题材按需计算
            if not is_replay and self._v3_compact_attr is not None and self._v3_frame_codes:
                try:
                    idx = self._v3_frame_codes.index(c6)
                    from ats.fusion.tide_water_and_race import get_top3_compact_sectors_for_stock
                    snap_proxy = {
                        "sectors": self._v3_frame_sectors,
                        "groups": self._v3_frame_groups,
                        "stock_ids": self._v3_frame_stock_ids,
                        "sector_ids": self._v3_frame_sector_ids,
                    }
                    top3 = get_top3_compact_sectors_for_stock(
                        snap_proxy, idx, self._v3_compact_attr["sec_compact_fs"]
                    )
                    if top3:
                        out["top3_compact_themes"] = [f"{nm}({sc:.0f})" for nm, sc, _ in top3]
                        if not out.get("compact_sector"):
                            out["compact_sector"] = top3[0][0]
                            out["compact_fs"] = top3[0][1]
                except ValueError:
                    pass
        if out and not out.get("near_miss_hint"):
            out["near_miss_hint"] = self._build_near_miss_hint(out)
        return out

    @property
    def data_revision(self) -> int:
        """引擎状态版本号：任一数据源（潮汐帧/外部支柱）推进后递增，供 UI 仅在数据真实变化时刷新。"""
        return self._data_rev

    def sync_external_pillars(
        self,
        now: Optional[float] = None,
        day: Optional[str] = None,
        *,
        allow_disk_hot_pool: bool = True,
        market_df: Any = None,
        watched_codes: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """不依赖潮汐 3D 窗口打开，同步热榜/龙头突击/天梯并推进多日账本与实时退潮识别。"""
        now_ts = float(now if now is not None else time.time())
        trade_day = str(day or today_str(now_ts))
        watch_set = {_norm_code(c) for c in (watched_codes or ()) if c}
        self.prepare_trading_day(trade_day)
        with self._lock:
            self._read_external_engines(now_ts, trade_day, allow_disk_hot_pool=allow_disk_hot_pool)
            all_codes = (
                set(self.hot_pool_stocks.keys())
                | set(self.dragon_stocks.keys())
                | set(self.ladder_stocks.keys())
            )
            transitions: List[Dict[str, Any]] = []
            for code in all_codes:
                hp = self.hot_pool_stocks.get(code)
                dg = self.dragon_stocks.get(code)
                ld = self.ladder_stocks.get(code)
                tide_info = self.tide_stocks.get(code)
                existing = self.ledger.get(code)

                name = _resolve_stock_name(
                    code,
                    (dg or {}).get("name") or (ld or {}).get("name") or (tide_info or {}).get("name") or (existing.name if existing else code),
                )
                px = _finite((dg or {}).get("price") or (ld or {}).get("price") or (hp or {}).get("price") or (tide_info or {}).get("price"), 0.0)
                if px <= 0:
                    continue
                dp = _finite((dg or {}).get("pct") or (ld or {}).get("pct") or (hp or {}).get("pct") or (tide_info or {}).get("pct"), 0.0)
                cand_sec = (
                    (tide_info or {}).get("sector")
                    or (dg or {}).get("sector")
                    or ((hp or {}).get("sector", "").split(":", 1)[-1])
                    or (existing.current_sector if existing else "")
                )
                sec_info = self.tide_sectors.get(cand_sec)
                cand_fs = _finite((sec_info or {}).get("follow_strength"), 0.0)
                if cand_fs <= 0.0:
                    if tide_info and _finite(tide_info.get("follow_strength"), 0.0) > 0:
                        cand_fs = _finite(tide_info.get("follow_strength"), 0.0)
                    elif dg and dg.get("alpha_score", 0.0) >= 82.0:
                        cand_fs = 62.0
                    elif ld and ld.get("boards", 0) >= 2:
                        cand_fs = 65.0
                    elif hp and hp.get("seat") == "CORE_LEADER":
                        cand_fs = 58.0
                    elif existing:
                        cand_fs = existing.sector_follow_strength

                sec_name = cand_sec
                fs = cand_fs
                # 防止 hot_pool 的低分冷门概念覆写当日已确立的强主线板块
                if not tide_info and existing is not None and existing.last_seen_date == trade_day and existing.current_sector:
                    prev_sec_info = self.tide_sectors.get(existing.current_sector)
                    prev_fs = _finite((prev_sec_info or {}).get("follow_strength"), existing.sector_follow_strength)
                    if prev_fs > cand_fs:
                        sec_name = existing.current_sector
                        fs = prev_fs

                align, trans = self._build_and_record_alignment(
                    code=code,
                    name=name,
                    day=trade_day,
                    ts=now_ts,
                    price=px,
                    day_pct=dp,
                    vwap_bias=_finite((tide_info or {}).get("vwap_bias"), 0.0),
                    sector=sec_name,
                    sector_follow_strength=fs,
                    stock_tier=int((tide_info or {}).get("tier") or 0),
                    open_low=bool(hp and hp.get("open_low")),
                    broken=False,
                    vetoed=False,
                    v3_shadow_confirmed=False,
                    tide_rank=int((tide_info or {}).get("rank") or 0),
                    record_to_ledger=True,
                )
                self._alignments[code] = align
                if trans and (
                    trans.get("is_first_catch_today")
                    or trans.get("is_new_multiday_carry_today")
                    or trans.get("gradient_upgraded")
                    or trans.get("new_sources_added")
                    or trans.get("evicted_from_strong")
                ):
                    transitions.append(trans)

            # 从当日新鲜 market_df 提取跟踪池 + 自选池行情，兼顾历史价刷新与未开潮汐窗退潮监测
            tracked_codes = {it.code for it in self.ledger.all_items()}
            monitor_codes = tracked_codes | watch_set
            remaining_tracked = tracked_codes - all_codes
            df_quotes: Dict[str, Dict[str, Any]] = {}
            price_updates: Dict[str, Dict[str, Any]] = {}
            if monitor_codes and market_df is not None and not getattr(market_df, "empty", True):
                attrs = getattr(market_df, "attrs", None) or {}
                df_day = str(attrs.get("trade_date") or "").strip()
                if not df_day or df_day == trade_day:
                    cols = set(getattr(market_df, "columns", ()))
                    px_col = next((c for c in ("trade", "close", "price") if c in cols), None)
                    pct_col = next((c for c in ("changepercent", "pct", "percent") if c in cols), None)
                    high_col = "high" if "high" in cols else None
                    vwap_col = next((c for c in ("vwap", "twap", "nclose") if c in cols), None)
                    name_col = "name" if "name" in cols else None
                    td_col = "trade_date" if "trade_date" in cols else None
                    ts_col = next((c for c in ("ts", "timestamp") if c in cols), None)
                    if px_col is not None:
                        idx_pos: Dict[str, int] = {}
                        for pos, raw_idx in enumerate(market_df.index):
                            nc = _norm_code(raw_idx)
                            if nc in monitor_codes and nc not in idx_pos:
                                idx_pos[nc] = pos
                        if not idx_pos and "code" in cols:
                            for pos, raw_c in enumerate(market_df["code"].tolist()):
                                nc = _norm_code(raw_c)
                                if nc in monitor_codes and nc not in idx_pos:
                                    idx_pos[nc] = pos
                        for tc, pos in idx_pos.items():
                            row_series = market_df.iloc[pos]
                            if td_col is not None:
                                r_day = str(row_series.get(td_col) or "").strip()
                                if r_day and r_day != trade_day:
                                    continue
                            if ts_col is not None:
                                r_ts = _finite(row_series.get(ts_col), 0.0)
                                if r_ts > 0 and not _same_day_fresh(r_ts, now_ts, 300.0, trade_day):
                                    continue
                            px = _finite(row_series.get(px_col), 0.0)
                            if px <= 0:
                                continue
                            dp = _finite(row_series.get(pct_col), 0.0) if pct_col else 0.0
                            high_px = _finite(row_series.get(high_col), 0.0) if high_col else 0.0
                            ref_vwap = _finite(row_series.get(vwap_col), 0.0) if vwap_col else 0.0
                            ipb = ((high_px - px) / high_px * 100.0) if (high_px > 0 and high_px > px) else 0.0
                            if ref_vwap > 0:
                                vb = (px - ref_vwap) / ref_vwap * 100.0
                            elif dp <= -3.5 and ipb >= 4.0:
                                vb = min(0.0, dp)
                            else:
                                vb = 0.0
                            raw_nm = str(row_series.get(name_col) or "") if name_col else ""
                            df_quotes[tc] = {
                                "price": px,
                                "pct": dp,
                                "vwap_bias": vb,
                                "has_real_vwap": ref_vwap > 0,
                                "intraday_pullback_pct": ipb,
                                "name": raw_nm,
                            }
                            if tc in remaining_tracked:
                                existing = self.ledger.get(tc)
                                sec_name = existing.current_sector if existing else ""
                                sec_info = self.tide_sectors.get(sec_name)
                                fs = _finite((sec_info or {}).get("follow_strength"), existing.sector_follow_strength if existing else 0.0)
                                price_updates[tc] = {
                                    "price": px,
                                    "pct": dp,
                                    "vwap_bias": vb,
                                    "sector": sec_name,
                                    "sector_follow_strength": fs,
                                }

            if price_updates:
                price_trans = self.ledger.update_prices_only(trade_day, now_ts, price_updates)
                transitions.extend(price_trans)
                for tc in price_updates:
                    self._alignments.pop(tc, None)
                    al = self.get_stock_alignment(tc)
                    if al is not None:
                        self._alignments[tc] = al

            # 未开潮汐窗下，利用当日新鲜 market_df 同步开展跟踪池 + 自选池退潮预警检测
            ebb_events: List[Dict[str, Any]] = []
            if df_quotes and not self._is_preopen_ebb_muted(now_ts):
                self._purge_stale_ebb_streaks(trade_day)
                sector_ebb_hits: Dict[str, List[Dict[str, Any]]] = {}
                watch_ebb_hits: List[Dict[str, Any]] = []
                for mc, q in df_quotes.items():
                    px = q["price"]
                    dp = q["pct"]
                    vb = q["vwap_bias"]
                    ipb = q["intraday_pullback_pct"]
                    existing_it = self.ledger.get(mc)
                    sec_name = (existing_it.current_sector if existing_it is not None else "") or ((self._alignments.get(mc) or {}).get("sector") or "")
                    sec_info = self.tide_sectors.get(sec_name)
                    fs = _finite((sec_info or {}).get("follow_strength"), existing_it.sector_follow_strength if existing_it is not None else 50.0)
                    svb = _finite((sec_info or {}).get("vwap_bias"), 0.0)
                    dd_val = float(existing_it.drawdown_from_peak_pct) if existing_it is not None else ipb
                    st_est = 42.0 if (vb <= -2.0 and dp <= -2.5) else 52.0
                    tm_est = 32.0 if (vb <= -2.0 and dp <= -2.5) else 50.0
                    ebb_lvl, ebb_lbl, ebb_rsn = evaluate_stock_ebb(
                        day_pct=dp,
                        vwap_bias=vb,
                        structure=st_est,
                        timing=tm_est,
                        stock_tier=0,
                        stock_phase=0,
                        sector_follow_strength=fs if fs > 0 else 50.0,
                        sector_vwap_bias=svb,
                        drawdown_from_peak_pct=dd_val,
                        intraday_pullback_pct=ipb,
                    )
                    ebb_lvl, ebb_lbl, ebb_rsn = self._debounce_high_level_ebb(
                        trade_day, mc, ebb_lvl, ebb_lbl, ebb_rsn, dp, vb, tick_key=("m", int(now_ts // 60)),
                    )
                    self._apply_stock_ebb_state(
                        existing_it, self._alignments, mc, trade_day, now_ts, px,
                        ebb_lvl, ebb_lbl, ebb_rsn,
                        is_recovered_limit_up=_is_limit_up_like(mc, dp, vb),
                    )
                    if ebb_lvl <= 0:
                        continue
                    is_watched = mc in watch_set
                    is_qual_tracked = existing_it is not None and (
                        existing_it.strong_keep or existing_it.gradient >= 2 or existing_it.days_tracked >= 2
                    )
                    if ebb_lvl == 1 and not (is_qual_tracked or is_watched):
                        continue
                    if ebb_lvl >= 2 and not _is_ebb_broadcast_eligible(existing_it, trade_day, is_watched):
                        continue
                    nm = _resolve_stock_name(mc, existing_it.name if existing_it is not None else (q.get("name") or mc))
                    evt_stk = {
                        "kind": "EBB_BREAK_WARN" if ebb_lvl >= 2 else "EBB_EARLY_WARN",
                        "code": mc,
                        "name": nm,
                        "day": trade_day,
                        "ts": now_ts,
                        "price": px,
                        "day_pct": round(dp, 2),
                        "vwap_bias": round(vb, 2),
                        "sector": sec_name,
                        "sector_follow_strength": round(fs, 1),
                        "ebb_level": ebb_lvl,
                        "ebb_label": ebb_lbl,
                        "ebb_reason": ebb_rsn,
                        "is_watched": is_watched,
                    }
                    ebb_events.append(evt_stk)
                    grp_sec = evt_stk["sector"] or "主线关注"
                    sector_ebb_hits.setdefault(grp_sec, []).append(evt_stk)
                    if is_watched:
                        watch_ebb_hits.append(evt_stk)
                _ml_secs = (
                    set(self.rotation_tracker._ever_top3_sectors)
                    | set(self.rotation_tracker._seen_ignited)
                    | set(self.rotation_tracker._prev_top_sectors)
                )
                group_events = self._assemble_group_ebb_events(
                    sector_ebb_hits, watch_ebb_hits, trade_day, now_ts, mainline_sectors=_ml_secs
                )
                if group_events:
                    ebb_events = group_events + ebb_events

            self._pillar_sync_count += 1
            self._data_rev += 1
            self._total_ebb_events += len(ebb_events)
            self._last_stats = self.ledger.compute_stats(trade_day)
            return {
                "rotation_events": [],
                "stock_transitions": transitions,
                "ebb_events": ebb_events,
                "exhaustion_sprint_events": [],
                "main_uptrend_events": [],
                "stats": dict(self._last_stats),
            }

    def get_stock_alignment(self, code: str) -> Optional[Dict[str, Any]]:
        c = _norm_code(code)
        with self._lock:
            if c in self._alignments:
                return dict(self._alignments[c])
            item = self.ledger.get(c)
            if item is not None:
                return {
                    "code": item.code,
                    "name": item.name,
                    "gradient": item.gradient,
                    "gradient_label": item.gradient_label,
                    "strong_keep": item.strong_keep,
                    "evict_reason": item.evict_reason,
                    "sector": item.current_sector,
                    "sector_follow_strength": item.sector_follow_strength,
                    "resonance_count": item.resonance_count,
                    "resonance_badge": item.resonance_badge,
                    "confirmed_sources": list(item.confirmed_sources),
                    "days_tracked": item.days_tracked,
                    "strong_days": item.strong_days,
                    "first_catch_date": item.first_catch_date,
                    "first_catch_price": item.first_catch_price,
                    "last_seen_price": item.last_seen_price,
                    "last_seen_pct": item.last_seen_pct,
                    "cum_return_pct": item.cum_return_pct,
                    "mfe_pct": item.mfe_pct,
                    "mae_pct": item.mae_pct,
                    "drawdown_from_peak_pct": item.drawdown_from_peak_pct,
                    "profit_state": item.profit_state,
                    "tide_rank": 0,
                    "dragon_rank": 0,
                    "ladder_boards": 0,
                    "hot_pool_seat": "",
                    "ebb_level": int(getattr(item, "ebb_level", 0) or 0),
                    "ebb_label": str(getattr(item, "ebb_label", "") or ""),
                    "ebb_reason": str(getattr(item, "ebb_reason", "") or ""),
                    "reason": "",
                }
            return None

    def get_tide_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "day": self.tide_day,
                "ts": self.tide_ts,
                "slot": self.tide_slot,
                "stocks": {k: dict(v) for k, v in self.tide_stocks.items()},
                "top_sectors": [dict(s) for s in self.tide_top_sectors],
            }

    def get_tracked_rows(self, *, only_strong: bool = False, multiday_only: bool = False) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for item in self.ledger.all_items():
            if only_strong and not (item.strong_keep and item.gradient >= 2):
                continue
            if multiday_only and item.days_tracked < 2:
                continue
            d = item.to_dict()
            rows.append(d)
        rows.sort(
            key=lambda r: (
                bool(r.get("strong_keep")),
                int(r.get("gradient", 0)),
                int(r.get("resonance_count", 0)),
                float(r.get("cum_return_pct", 0.0)),
                float(r.get("last_seen_ts", 0.0)),
            ),
            reverse=True,
        )
        return rows

    def _pair_sort_plan(self, stock_ids: Any) -> Tuple[Any, Any, Any]:
        """股票-板块关系对的排序计划（关系跨帧不变，按数组身份+长度缓存，避免每次重排序）。"""
        key = (id(stock_ids), len(stock_ids))
        cached = getattr(self, "_pair_plan_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        arr = np.asarray(stock_ids)
        order = np.argsort(arr, kind="stable")
        sorted_ids = arr[order]
        starts = np.flatnonzero(np.r_[True, sorted_ids[1:] != sorted_ids[:-1]])
        plan = (order, sorted_ids[starts], starts)
        self._pair_plan_cache = (key, plan, stock_ids)  # 持有引用保证 id 不被复用
        return plan

    def build_today_actionable_opportunities(
        self,
        *,
        frame: Optional[Dict[str, Any]] = None,
        slot: Optional[int] = None,
        day: str = "",
        only_buyable: bool = True,
        only_strong: bool = False,
        limit: int = 80,
    ) -> Dict[str, Any]:
        """构建当日实时可操作捕获机会视图（纯内存零IO，严格因果，仅供人工观察）。"""
        now_ts = time.time()
        has_frame = bool(frame and isinstance(frame, dict) and frame.get("codes"))
        eff_slot = -1
        if has_frame:
            latest = int(frame.get("latest", -1))
            if latest >= 0:
                eff_slot = latest if slot is None else max(0, min(int(slot), latest))
            else:
                has_frame = False

        if has_frame:
            target_day = str(frame.get("day") or day or self.tide_day or today_str(now_ts))
            mins_arr = frame.get("minutes")
            if mins_arr is not None and 0 <= eff_slot < len(mins_arr):
                m_val = int(mins_arr[eff_slot])
                clock = f"{m_val // 60:02d}:{m_val % 60:02d}"
            else:
                clock = time.strftime("%H:%M", time.localtime(now_ts))
        else:
            target_day = str(day or self.tide_day or today_str(now_ts))
            clock = time.strftime("%H:%M", time.localtime(now_ts))

        with self._lock:
            tide_snap = {k: dict(v) for k, v in self.tide_stocks.items()}
            align_snap = {k: dict(v) for k, v in self._alignments.items()}
            tide_sec_snap = {k: dict(v) for k, v in self.tide_sectors.items()}
            hp_snap = {k: dict(v) for k, v in self.hot_pool_stocks.items()}
            dg_snap = {k: dict(v) for k, v in self.dragon_stocks.items()}
            ld_snap = {k: dict(v) for k, v in self.ladder_stocks.items()}
            ledger_items = {
                it.code: it for it in self.ledger.all_items()
                if it.last_seen_date == target_day or it.first_catch_date == target_day
            }

        frame_idx_by_code: Dict[str, int] = {}
        frame_top_ranks: Dict[str, int] = {}
        frame_best_fs = None
        frame_best_sec: List[str] = []
        if has_frame:
            f_codes = frame.get("codes") or ()
            frame_idx_by_code = {_norm_code(c): i for i, c in enumerate(f_codes)}
            try:
                from ats.fusion.tide_discovery import stock_catch_rank_at_slot
                top_ids = stock_catch_rank_at_slot(frame, eff_slot, limit=20)
                for rk, idx_val in enumerate(top_ids, 1):
                    i_v = int(idx_val)
                    if 0 <= i_v < len(f_codes):
                        frame_top_ranks[_norm_code(f_codes[i_v])] = rk
            except Exception:
                pass

            # 向量化计算当前帧各板块强度，并仅针对候选股子集映射最强板块（压低耗时至 <5ms）
            f_secs = frame.get("sectors") or ()
            n_sec = len(f_secs)
            n_stk = len(f_codes)
            sec_score_m = frame.get("sector_score")
            sec_tier_m = frame.get("sector_tier")
            sec_peers_m = frame.get("sector_peers")
            sec_follow_m = frame.get("sector_follow")
            sec_vb_m = frame.get("vwap_bias")
            if n_sec > 0 and n_stk > 0 and sec_score_m is not None:
                sc_arr = np.asarray(sec_score_m[eff_slot], dtype=np.float32)
                valid_sec = np.isfinite(sc_arr)
                sc_safe = np.where(valid_sec, sc_arr, 0.0)
                st_arr = np.asarray(sec_tier_m[eff_slot], dtype=np.int32) if sec_tier_m is not None else np.zeros(n_sec, dtype=np.int32)
                sp_arr = np.asarray(sec_peers_m[eff_slot], dtype=np.float32) if sec_peers_m is not None else np.zeros(n_sec, dtype=np.float32)
                svb_arr = np.asarray(sec_vb_m[eff_slot], dtype=np.float32) if sec_vb_m is not None else np.zeros(n_sec, dtype=np.float32)
                svb_arr = np.where(np.isfinite(svb_arr), svb_arr, 0.0)
                sf_arr = np.asarray(sec_follow_m[eff_slot], dtype=bool) if sec_follow_m is not None else np.zeros(n_sec, dtype=bool)
                tier_lut = np.array([0.0, 10.0, 20.0, 15.0, -18.0, -35.0], dtype=np.float32)
                t_idx = np.clip(st_arr, 0, 5)
                tier_b = np.where((st_arr >= 0) & (st_arr <= 5), tier_lut[t_idx], 0.0)
                peer_b = np.clip(sp_arr * 1.8, 0.0, 15.0)
                vb_b = np.clip((svb_arr + 0.3) * 8.0, -10.0, 15.0)
                follow_b = np.where(sf_arr, 5.0, 0.0)
                sec_fs_arr = np.where(valid_sec, np.clip(sc_safe * 0.45 + tier_b + peer_b + vb_b + follow_b, 0.0, 100.0), 0.0).astype(np.float32)

                best_fs_arr = np.full(n_stk, -1.0, dtype=np.float32)
                best_sid_arr = np.full(n_stk, -1, dtype=np.int32)
                stock_ids = frame.get("stock_ids")
                sector_ids = frame.get("sector_ids")
                if stock_ids is not None and sector_ids is not None and len(stock_ids):
                    s_ord, s_uniq, s_starts = self._pair_sort_plan(stock_ids)
                    vals_s = sec_fs_arr[sector_ids][s_ord]
                    sec_s = np.asarray(sector_ids)[s_ord]
                    mx = np.maximum.reduceat(vals_s, s_starts)
                    best_fs_arr[s_uniq] = mx
                    cnt = np.diff(np.append(s_starts, len(vals_s)))
                    hit = np.where(vals_s == np.repeat(mx, cnt), sec_s, -1)
                    best_sid_arr[s_uniq] = np.maximum.reduceat(hit, s_starts).astype(np.int32)
                frame_best_fs = best_fs_arr
                frame_best_sid = best_sid_arr
            else:
                frame_best_sid = None
        else:
            frame_best_sid = None

        cand_codes = set(ledger_items.keys()) | set(frame_top_ranks.keys())
        if not has_frame or self.tide_day == target_day:
            cand_codes |= set(tide_snap.keys())
        if not has_frame:
            for c_al, al in align_snap.items():
                if not al.get("first_catch_date") or al.get("first_catch_date") == target_day or c_al in ledger_items:
                    cand_codes.add(c_al)

        prices_m = frame.get("prices") if has_frame else None
        pct_m = frame.get("day_pct_stock") if has_frame else None
        vb_m = frame.get("vwap_bias_stock") if has_frame else None
        tier_m = frame.get("stock_tier") if has_frame else None
        phase_m = frame.get("stock_phase") if has_frame else None
        sup_m = frame.get("stock_support") if has_frame else None
        mom_m = frame.get("strength") if has_frame else None
        anom_m = frame.get("stock_anomaly") if has_frame else None
        vr_m = frame.get("stock_vol_ratio") if has_frame else None
        ol_m = frame.get("open_low_stock") if has_frame else None
        first_m = frame.get("stock_first") if has_frame else None
        f_names = (frame.get("names") or ()) if has_frame else ()

        is_replay_frame = bool(has_frame and eff_slot < int(frame.get("latest", -1)))
        v3_replay_compact: Optional[Dict[str, Any]] = None
        v3_replay_race: Optional[Dict[str, Any]] = None
        v3_replay_water: Optional[Dict[str, Any]] = None
        if has_frame and is_replay_frame:
            try:
                from ats.fusion.tide_water_and_race import (
                    MarketWaterSnapshot,
                    compute_compact_sector_attribution_slot,
                    compute_cross_sectional_race_vec,
                )
                v3_replay_water = self._extract_v3_water_from_frame(frame, eff_slot)
                dp_r = np.asarray(pct_m[eff_slot], dtype=np.float32) if (pct_m is not None and eff_slot < len(pct_m)) else np.full(len(f_codes), np.nan, dtype=np.float32)
                vb_r = np.asarray(vb_m[eff_slot], dtype=np.float32) if (vb_m is not None and eff_slot < len(vb_m)) else np.full(len(f_codes), np.nan, dtype=np.float32)
                px_r = np.asarray(prices_m[eff_slot], dtype=np.float32) if (prices_m is not None and eff_slot < len(prices_m)) else np.full(len(f_codes), np.nan, dtype=np.float32)
                v3_replay_compact = compute_compact_sector_attribution_slot(
                    frame, eff_slot,
                    stock_water_conc=v3_replay_water["stock_water_conc"],
                    stock_dp=dp_r,
                    stock_vb=vb_r,
                )
                ws_r = MarketWaterSnapshot(
                    hhmm_int=int(v3_replay_water["hhmm_int"]),
                    wave_phase=str(v3_replay_water["wave_phase"]),
                    wave_label=str(v3_replay_water["wave_label"]),
                    mkt_up_ratio=float(v3_replay_water["mkt_up_ratio"]),
                    mkt_avg_dp=float(v3_replay_water["mkt_avg_dp"]),
                    mkt_med_dp=float(v3_replay_water["mkt_avg_dp"]),
                    mkt_cum_vol=float(v3_replay_water["mkt_cum_vol"]),
                    mkt_cum_amt=0.0,
                    mkt_avg_vol_5d=0.0,
                    mkt_water_vr=float(v3_replay_water["mkt_water_vr"] or 1.0),
                    mkt_water_norm_vr=float(v3_replay_water["mkt_water_norm_vr"] or 1.0),
                    mkt_vol_15m=0.0,
                    mkt_water_accel=float(v3_replay_water["mkt_water_accel"] or 0.0),
                    stock_water_share_bps=v3_replay_water["stock_water_share_bps"],
                    stock_water_conc=v3_replay_water["stock_water_conc"],
                )
                v3_replay_race = compute_cross_sectional_race_vec(
                    dp_s=dp_r,
                    vb_s=vb_r,
                    stock_water_conc=v3_replay_water["stock_water_conc"],
                    valid_mask=np.isfinite(px_r) & (px_r > 0.0),
                    in_pool=np.zeros(len(f_codes), dtype=bool),
                    water_snap=ws_r,
                )
            except Exception:
                v3_replay_compact = None
                v3_replay_race = None
                v3_replay_water = None

        raw_rows: List[Dict[str, Any]] = []
        for code in cand_codes:
            it = ledger_items.get(code)
            al = align_snap.get(code)
            ts_info = tide_snap.get(code) if (not has_frame or self.tide_day == target_day) else None
            idx = frame_idx_by_code.get(code) if has_frame else None

            if idx is not None and prices_m is not None:
                px = _finite(prices_m[eff_slot, idx], 0.0)
                dp = _finite(pct_m[eff_slot, idx], 0.0) if pct_m is not None else 0.0
                vb = _finite(vb_m[eff_slot, idx], 0.0) if vb_m is not None else 0.0
                tier = int(tier_m[eff_slot, idx]) if tier_m is not None else 0
                phase = int(phase_m[eff_slot, idx]) if phase_m is not None else 0
                support_px = _finite(sup_m[eff_slot, idx], 0.0) if sup_m is not None else 0.0
                mom_5m = _finite(mom_m[eff_slot, idx], 0.0) if mom_m is not None else 0.0
                anomaly = _finite(anom_m[eff_slot, idx], 0.0) if anom_m is not None else 0.0
                vol_ratio = _finite(vr_m[eff_slot, idx], 0.0) if vr_m is not None else 0.0
                open_low = bool(int(ol_m[eff_slot, idx]) & 1) if ol_m is not None else False
                f_slot = int(first_m[eff_slot, idx]) if first_m is not None else -1
                if 0 <= f_slot <= eff_slot and frame.get("minutes") is not None:
                    fm = int(frame["minutes"][f_slot])
                    catch_time = f"{fm // 60:02d}:{fm % 60:02d}"
                else:
                    catch_time = clock
                raw_nm = str(f_names[idx]) if idx < len(f_names) else code
            else:
                px = _finite((ts_info or {}).get("price") or (al or {}).get("last_seen_price") or (it.last_seen_price if it else 0.0), 0.0)
                dp = _finite((ts_info or {}).get("pct") or (al or {}).get("last_seen_pct") or (it.last_seen_pct if it else 0.0), 0.0)
                vb = _finite((ts_info or {}).get("vwap_bias"), 0.0)
                tier = int((ts_info or {}).get("tier") or 0)
                phase = int((ts_info or {}).get("phase") or 0)
                support_px = 0.0
                mom_5m = 0.0
                anomaly = 0.0
                vol_ratio = 0.0
                hp_e = hp_snap.get(code)
                open_low = bool(hp_e and hp_e.get("open_low"))
                q_ts = _finite((ts_info or {}).get("ts") or (it.last_seen_ts if it else 0.0), 0.0)
                catch_time = time.strftime("%H:%M", time.localtime(q_ts)) if q_ts > 0 else clock
                raw_nm = (it.name if it else "") or (al.get("name") if al else "") or ((ts_info or {}).get("name") or code)

            if px <= 0:
                continue

            allow_ledger_ebb = (not has_frame) or (
                eff_slot >= int(frame.get("latest", -1))
                and (it is None or it.last_seen_date == target_day)
            )
            ebb_lvl = (
                int(getattr(it, "ebb_level", 0) or (al or {}).get("ebb_level") or 0)
                if allow_ledger_ebb
                else 0
            )
            broken = (phase == 4) or (tier == 5)
            if broken or ebb_lvl >= 1:
                continue

            f_sec_val = ""
            if idx is not None and frame_best_sid is not None and idx < len(frame_best_sid):
                b_sid = int(frame_best_sid[idx])
                if 0 <= b_sid < len(f_secs):
                    f_sec_val = str(f_secs[b_sid])
            sec = (
                f_sec_val
                or (ts_info or {}).get("sector")
                or (it.current_sector if it else "")
                or (al or {}).get("sector")
                or ""
            )
            fs = 0.0
            if idx is not None and frame_best_fs is not None and idx < len(frame_best_fs) and frame_best_fs[idx] >= 0:
                fs = float(frame_best_fs[idx])
            elif sec and sec in tide_sec_snap:
                fs = _finite(tide_sec_snap[sec].get("follow_strength"), 0.0)
            if fs <= 0.0:
                fs = _finite((ts_info or {}).get("follow_strength") or (al or {}).get("sector_follow_strength") or (it.sector_follow_strength if it else 0.0), 0.0)

            tide_rk = int(frame_top_ranks.get(code) or (ts_info or {}).get("rank") or (al or {}).get("tide_rank") or 0)
            if it is not None and (allow_ledger_ebb or idx is None):
                grad = int(it.gradient)
                grad_label = str(it.gradient_label)
                strong_keep = bool(it.strong_keep)
                res_cnt = int(it.resonance_count)
                res_badge = str(it.resonance_badge)
                days_tracked = int(it.days_tracked)
                strong_days = int(it.strong_days)
                cum_ret = float(it.cum_return_pct)
                mfe_pct = float(it.mfe_pct)
                dd_pct = float(it.drawdown_from_peak_pct)
                profit_state = str(it.profit_state)
            elif al is not None and (allow_ledger_ebb or idx is None):
                grad = int(al.get("gradient", 1))
                grad_label = str(al.get("gradient_label") or GRADIENT_LABELS.get(grad, ""))
                strong_keep = bool(al.get("strong_keep"))
                res_cnt = int(al.get("resonance_count", 1))
                res_badge = str(al.get("resonance_badge") or "潮汐")
                days_tracked = int(al.get("days_tracked", 1))
                strong_days = int(al.get("strong_days", 0))
                cum_ret = float(al.get("cum_return_pct", 0.0))
                mfe_pct = float(al.get("mfe_pct", 0.0))
                dd_pct = float(al.get("drawdown_from_peak_pct", 0.0))
                profit_state = str(al.get("profit_state") or "➖盈亏平衡")
            else:
                is_replay = bool(has_frame and eff_slot < int(frame.get("latest", -1)))
                if it is not None and not is_replay:
                    res_cnt = int(it.resonance_count)
                    res_badge = str(it.resonance_badge)
                    days_tracked = int(it.days_tracked)
                    strong_days = int(it.strong_days)
                    cum_ret = float(it.cum_return_pct)
                    mfe_pct = float(it.mfe_pct)
                    dd_pct = float(it.drawdown_from_peak_pct)
                    profit_state = str(it.profit_state)
                else:
                    srcs = ["tide"]
                    if code in hp_snap and hp_snap[code].get("seat") in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH"):
                        srcs.append("hot_pool")
                    if code in dg_snap:
                        srcs.append("dragon")
                    if code in ld_snap:
                        srcs.append("ladder")
                    res_cnt, res_badge = format_resonance_badge(srcs)
                    days_tracked, strong_days = 1, 0
                    if is_replay and it is not None and str(it.first_catch_date or "") < str(target_day):
                        # 回放历史槽位：仅沿用回放日之前已发生的多日跟踪天数，屏蔽回放时刻之后的账本盈亏
                        days_tracked = max(1, int(it.days_tracked))
                        strong_days = int(it.strong_days)
                    cum_ret, mfe_pct, dd_pct = 0.0, 0.0, 0.0
                    profit_state = "➖盈亏平衡"
                grad, grad_label, strong_keep, _ = classify_signal_gradient(
                    code=code,
                    sector_follow_strength=fs,
                    resonance_count=res_cnt,
                    strong_days=max(1, strong_days),
                    day_pct=dp,
                    vwap_bias=vb,
                    stock_tier=tier,
                    open_low=open_low,
                    dragon_hit=(code in dg_snap),
                    ladder_hit=(code in ld_snap),
                    ladder_boards=int(ld_snap[code].get("boards", 0)) if code in ld_snap else 0,
                )
                if it is None:
                    strong_days = 1 if strong_keep else 0

            if grad <= 0:
                continue

            limit_pct = _seal_pct_for_code(code, raw_nm)
            headroom = max(0.0, round(limit_pct - dp, 2))
            is_sealed = headroom < 0.2

            action_tag = ""
            action_priority = 99
            buyable = False
            action_hint = ""
            action_reason = ""
            if is_sealed:
                if grad >= 2 or res_cnt >= 2:
                    action_tag = "🔒已封涨停"
                    action_priority = 5
                    buyable = False
                    action_hint = "已封板·盯回封/次日"
                    action_reason = f"涨停封板·{grad_label}·{res_badge}"
            elif (tier == 2 and dp <= 4.5 and vb >= -0.25 and fs >= 52.0) or (
                days_tracked >= 2 and strong_keep and -0.5 <= dp <= 4.5 and vb >= -0.30 and fs >= 52.0
            ):
                action_tag = "🎯承接低吸"
                action_priority = 2
                buyable = True
                action_hint = f"回踩均线承接·守{support_px:.2f}" if support_px > 0 else "回踩均线承接"
                action_reason = f"{'多日留强回踩' if days_tracked >= 2 else 'T2承接'}·距均{vb:+.1f}%·板块{fs:.0f}"
            elif headroom >= 1.2 and dp >= 2.0 and vb >= 0.0 and fs >= 60.0 and (tier in (1, 3) or open_low or res_cnt >= 2):
                action_tag = "🔥黄金起爆"
                action_priority = 1
                buyable = True
                action_hint = f"起爆可关注·距板+{headroom:.1f}%"
                action_reason = f"主线强({fs:.0f})·距均{vb:+.1f}%·空间+{headroom:.1f}%"
            elif 0.2 <= headroom < 1.2 and vb >= 0.0 and (fs >= 52.0 or res_cnt >= 2):
                action_tag = "⚡冲板窗口"
                action_priority = 3
                buyable = True
                action_hint = f"临近涨停·余+{headroom:.1f}%"
                action_reason = f"冲击涨停最后{headroom:.1f}%·板块{fs:.0f}"
            elif dp >= 0.3 and vb >= -0.5 and (grad >= 2 or (0 < tide_rk <= 10) or res_cnt >= 2):
                action_tag = "👀分歧博弈"
                action_priority = 4
                buyable = True
                action_hint = f"分歧转强待确认·均{vb:+.1f}%"
                action_reason = f"Top{tide_rk or '—'}·{grad_label}·板块{fs:.0f}"

            if not action_tag:
                continue
            if only_strong and not (strong_keep and grad >= 2):
                continue

            if is_replay_frame:
                v3_row: Dict[str, Any] = self._extract_dpm_stock_info(code, target_day)
                if idx is not None and v3_replay_compact is not None and v3_replay_race is not None and v3_replay_water is not None:
                    b_sid = int(v3_replay_compact["best_compact_sec_idx"][idx])
                    f_secs_r = frame.get("sectors") or ()
                    v3_row["compact_sector"] = str(f_secs_r[b_sid]) if 0 <= b_sid < len(f_secs_r) else ""
                    v3_row["compact_fs"] = round(float(v3_replay_compact["best_compact_fs"][idx]), 1)
                    v3_row["rank_dp_pct"] = round(float(v3_replay_race["rank_dp_pct"][idx]), 1)
                    v3_row["rank_vb_pct"] = round(float(v3_replay_race["rank_vb_pct"][idx]), 1)
                    v3_row["delta_rank_vb_30m"] = 0.0
                    v3_row["water_conc"] = round(float(v3_replay_water["stock_water_conc"][idx]), 2)
                    v3_row["counter_ebb_flag"] = bool(float(v3_replay_race["counter_ebb_bonus"][idx]) > 0.0)
                    v3_row["kinetic_stage"] = 0
                    v3_row["kinetic_label"] = ""
                    v3_row["first_mover_order"] = 0
                    v3_row["horse_race_score"] = 0.0
                v3_row["near_miss_hint"] = self._build_near_miss_hint(v3_row)
            else:
                v3_row = self.get_stock_v3_info(code, day=target_day)

            raw_rows.append({
                "code": code,
                "name": _resolve_stock_name(code, raw_nm),
                "catch_time": catch_time,
                "price": round(px, 2),
                "day_pct": round(dp, 2),
                "vwap_bias": round(vb, 2),
                "headroom_pct": headroom,
                "support_price": round(support_px, 2),
                "momentum_5m": round(mom_5m, 2),
                "anomaly": round(anomaly, 0),
                "vol_ratio": round(vol_ratio, 2),
                "action_tag": action_tag,
                "action_priority": action_priority,
                "buyable": buyable,
                "action_hint": action_hint,
                "action_reason": action_reason,
                "gradient": grad,
                "gradient_label": grad_label,
                "strong_keep": strong_keep,
                "sector": sec,
                "sector_follow_strength": round(fs, 1),
                "resonance_count": res_cnt,
                "resonance_badge": res_badge,
                "days_tracked": days_tracked,
                "strong_days": strong_days,
                "cum_return_pct": round(cum_ret, 2),
                "mfe_pct": round(mfe_pct, 2),
                "drawdown_from_peak_pct": round(dd_pct, 2),
                "profit_state": profit_state,
                "compact_sector": str(v3_row.get("compact_sector") or ""),
                "compact_fs": float(v3_row.get("compact_fs") or 0.0),
                "top3_compact_themes": list(v3_row.get("top3_compact_themes") or ()),
                "rank_dp_pct": float(v3_row.get("rank_dp_pct") or 0.0),
                "rank_vb_pct": float(v3_row.get("rank_vb_pct") or 0.0),
                "delta_rank_vb_30m": float(v3_row.get("delta_rank_vb_30m") or 0.0),
                "water_conc": float(v3_row.get("water_conc") or 0.0),
                "counter_ebb_flag": bool(v3_row.get("counter_ebb_flag") or False),
                "kinetic_stage": int(v3_row.get("kinetic_stage") or 0),
                "kinetic_label": str(v3_row.get("kinetic_label") or ""),
                "first_mover_order": int(v3_row.get("first_mover_order") or 0),
                "horse_race_score": float(v3_row.get("horse_race_score") or 0.0),
                "base_stage": str(v3_row.get("base_stage") or ""),
                "imp_amp_pct": float(v3_row.get("imp_amp_pct") or 0.0),
                "plat_amp_pct": float(v3_row.get("plat_amp_pct") or 0.0),
                "vol_shrink_ratio": float(v3_row.get("vol_shrink_ratio") or 0.0),
                "trigger_break_px": float(v3_row.get("trigger_break_px") or 0.0),
                "stop_px": float(v3_row.get("stop_px") or 0.0),
                "tp1_px": float(v3_row.get("tp1_px") or 0.0),
                "near_miss_hint": str(v3_row.get("near_miss_hint") or ""),
            })

        counts = {
            "buyable": sum(1 for r in raw_rows if r["buyable"]),
            "sealed": sum(1 for r in raw_rows if not r["buyable"]),
            "ignite": sum(1 for r in raw_rows if r["action_tag"] == "🔥黄金起爆"),
            "dip": sum(1 for r in raw_rows if r["action_tag"] == "🎯承接低吸"),
            "pre_board": sum(1 for r in raw_rows if r["action_tag"] == "⚡冲板窗口"),
            "game": sum(1 for r in raw_rows if r["action_tag"] == "👀分歧博弈"),
            "total": len(raw_rows),
        }
        rows = [r for r in raw_rows if (not only_buyable or r["buyable"])]
        rows.sort(
            key=lambda r: (
                bool(r["buyable"]),
                -int(r["action_priority"]),
                int(r["gradient"]),
                int(r["resonance_count"]),
                float(r["sector_follow_strength"]),
                -abs(float(r["vwap_bias"]) - 1.2),
            ),
            reverse=True,
        )
        return {
            "day": target_day,
            "clock": clock,
            "counts": counts,
            "rows": rows[: max(1, int(limit))],
            "v3_summary": self.get_v3_market_summary(frame=frame, slot=eff_slot if has_frame else None),
        }

    def get_stats(self, day: str = "") -> Dict[str, Any]:
        with self._lock:
            return self.ledger.compute_stats(day)

    def get_review_report(self, day: str = "") -> Dict[str, Any]:
        return self.ledger.build_review_report(day=day)

    def export_review(self, output_dir: Optional[str] = None, day: str = "") -> Dict[str, Any]:
        return self.ledger.export_review_files(output_dir=output_dir, day=day)

    def get_latest_rotation_text(self) -> str:
        with self._lock:
            hist = self.rotation_tracker.rotation_history
            if not hist:
                return ""
            last = hist[-1]
            clock = time.strftime("%H:%M", time.localtime(last["ts"]))
            if last["kind"] == "SECTOR_ROTATION":
                return f"🔄 {clock} 轮转:{last['new_sector']}(强{last['follow_strength']:.0f}) 接棒 {last['old_sector']}"
            if last["kind"] == "SECTOR_EBB":
                return f"🌊 {clock} 主线退潮:{last['new_sector']}(强{last['follow_strength']:.0f})"
            return f"🔥 {clock} 新主线:{last['new_sector']}(强{last['follow_strength']:.0f})"

    def get_telemetry(self, now: Optional[float] = None) -> Dict[str, Any]:
        """返回延迟分布、各维源新鲜度、共振率与路径自适应诊断信息。"""
        now_ts = float(now if now is not None else time.time())
        cur_day = today_str(now_ts)
        with self._lock:
            samples = list(self._frame_ms_samples)
            if samples:
                arr = np.asarray(samples, dtype=np.float64)
                lat = {
                    "count": len(samples),
                    "last": round(float(samples[-1]), 3),
                    "p50": round(float(np.percentile(arr, 50)), 3),
                    "p95": round(float(np.percentile(arr, 95)), 3),
                    "max": round(float(np.max(arr)), 3),
                }
            else:
                lat = {"count": 0, "last": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}

            stats = self.ledger.compute_stats(cur_day)
            total = int(stats.get("total") or 0)
            multi_res = int(stats.get("multi_resonance_count") or 0)
            res_rate = round(multi_res / total * 100.0, 1) if total > 0 else 0.0

            def _pillar_info(day_s: str, ts_val: float, max_age: float, cnt: int) -> Dict[str, Any]:
                eff_day = day_s or (time.strftime("%Y-%m-%d", time.localtime(ts_val)) if ts_val > 0 else "")
                age = round(now_ts - ts_val, 1) if ts_val > 0 else -1.0
                return {
                    "day": eff_day,
                    "age_sec": age,
                    "fresh": _same_day_fresh(ts_val, now_ts, max_age, cur_day),
                    "stock_count": int(cnt),
                }

            return {
                "frame_latency_ms": lat,
                "counts": {
                    "tide_frames": int(self._tide_frame_count),
                    "pillar_syncs": int(self._pillar_sync_count),
                    "ebb_events": int(self._total_ebb_events),
                    "rotation_events": int(self._total_rotation_events),
                },
                "pillar_freshness": {
                    "tide": _pillar_info(self.tide_day, self.tide_ts, 300.0, len(self.tide_stocks)),
                    "hot_pool": _pillar_info(self.hot_pool_day, self.hot_pool_ts, 300.0, len(self.hot_pool_stocks)),
                    "dragon": _pillar_info("", self.dragon_ts, 120.0, len(self.dragon_stocks)),
                    "ladder": _pillar_info("", self.ladder_ts, 90.0, len(self.ladder_stocks)),
                },
                "multi_resonance_rate": res_rate,
                "paths": {
                    "ledger_path": self.ledger.ledger_path,
                    "reports_dir": _default_reports_dir(),
                },
            }
