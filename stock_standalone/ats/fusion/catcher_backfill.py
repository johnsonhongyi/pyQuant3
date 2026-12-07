# -*- coding: utf-8 -*-
"""ats/fusion/catcher_backfill.py — 潮汐捕手 + 梯度热榜 多日历史回补与初始化引擎。

职责边界：
1. 只读消费分钟缓存（TideSource）与历史热榜状态（hot_pool_<day>.json / hot_pool_ui_<day>.json），
   严格按时间顺序（从早到晚、从旧日到今日）推进 CatcherAlignmentEngine，不触发任何实盘语音/弹窗或交易下单。
2. 支持 pytest / 自定义沙箱目录隔离（pytest 下除非显式传 hot_pool_log_dir，不读取生产物理盘日志）。
3. 可安全运行于后台 QRunnable / ThreadPool，不阻塞 UI 主线程。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from ats.fusion.catcher_alignment import CatcherAlignmentEngine, _finite, _norm_code

log = logging.getLogger(__name__)


def _is_running_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _default_hot_pool_dir() -> str:
    try:
        from sys_utils import get_app_root
        return os.path.join(get_app_root(), "logs", "fusion_shadow")
    except Exception:
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "logs",
            "fusion_shadow",
        )


def _seat_entries_to_map(seats: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(seats, dict):
        return out
    for code, st in seats.items():
        if isinstance(st, dict):
            seat = str(st.get("seat") or "")
            watch_score = st.get("watch_score")
            price = st.get("price")
            pct = st.get("pct")
            primary_sector = st.get("primary_sector")
            last_valid_ts = st.get("last_valid_ts")
            ev = st.get("evidence") or {}
        else:
            seat = str(getattr(st, "seat", "") or "")
            watch_score = getattr(st, "watch_score", 0.0)
            price = getattr(st, "price", 0.0)
            pct = getattr(st, "pct", 0.0)
            primary_sector = getattr(st, "primary_sector", "")
            last_valid_ts = getattr(st, "last_valid_ts", 0.0)
            ev = getattr(st, "evidence", None) or {}
        if seat not in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH"):
            continue
        c = _norm_code(code)
        strength = ev.get("structure_strength") or {}
        out[c] = {
            "code": c,
            "seat": seat,
            "watch_score": _finite(watch_score, 0.0),
            "price": _finite(price, 0.0),
            "pct": _finite(pct, 0.0),
            "sector": str(primary_sector or ""),
            "open_low": bool(strength.get("open_low_vwap_confirmed")),
            "evicted": False,
            "ts": _finite(last_valid_ts, 0.0),
        }
    return out


def _load_historical_hot_pool_map(day: str, log_dir: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """只读提取指定交易日热榜的核心/光脚观察席位，优先走 load_hot_pool_ui_state（支持 RAMDisk 与 snapshot_codec）。"""
    if not log_dir:
        return {}
    try:
        from ats.fusion.hot_pool import load_hot_pool_ui_state
        hp_state = load_hot_pool_ui_state(day, log_dir=log_dir)
        if hp_state is not None and getattr(hp_state, "seats", None):
            parsed = _seat_entries_to_map(hp_state.seats)
            if parsed:
                return parsed
    except Exception:
        log.debug("[CatcherBackfill] load_hot_pool_ui_state 降级直读 JSON: %s", day, exc_info=True)

    if not os.path.isdir(log_dir):
        return {}
    candidates = (
        os.path.join(log_dir, f"hot_pool_{day}.json"),
        os.path.join(log_dir, f"hot_pool_ui_{day}.json"),
    )
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            seats = data.get("seats") if isinstance(data, dict) else None
            if not isinstance(seats, dict):
                continue
            return _seat_entries_to_map(seats)
        except Exception:
            log.debug("[CatcherBackfill] 读取历史热榜文件失败 %s", path, exc_info=True)
    return {}


def backfill_multiday_ledger(
    *,
    engine: Optional[CatcherAlignmentEngine] = None,
    days: int = 5,
    end_day: Optional[str] = None,
    sample_slots: Tuple[int, ...] = (8, 20, 60, 115, 151, 211),
    source: Any = None,
    hot_pool_log_dir: Optional[str] = None,
    include_hot_pool: bool = True,
    reset_existing: bool = False,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """基于分钟缓存与可选历史热榜状态，安全回补近 N 日捕手多日持续跟踪账本。"""
    eng = engine or CatcherAlignmentEngine.get_instance()
    own_source = source is None
    if own_source:
        from ats.fusion.market_tide import TideSource
        source = TideSource(include_signals=False, enable_tdx=False, max_cached_days=1)

    try:
        dates, _ = source.refresh("")
    except Exception as exc:
        log.warning("[CatcherBackfill] 读取可用交易日失败: %s", exc)
        return {"status": "error", "error": str(exc), "days": []}

    avail_days = sorted(str(d) for d in (dates or ()) if d)
    if end_day:
        avail_days = [d for d in avail_days if d <= str(end_day)]
    target_days = avail_days[-max(1, int(days)):]
    if not target_days:
        return {"status": "empty", "days": [], "summary_text": "无可用历史分钟缓存"}

    if reset_existing:
        with eng._lock:
            eng.ledger._items.clear()

    resolved_hp_dir = hot_pool_log_dir
    if resolved_hp_dir is None and include_hot_pool and not _is_running_pytest():
        resolved_hp_dir = _default_hot_pool_dir()

    rotation_count = 0
    processed_days: List[str] = []
    total_days = len(target_days)

    for idx, day in enumerate(target_days, 1):
        if callable(cancel_check) and cancel_check():
            break
        try:
            _, frame = source.refresh(day)
        except Exception as exc:
            log.debug("[CatcherBackfill] 跳过异常日 %s: %s", day, exc)
            continue
        if not frame or int(frame.get("latest", -1)) < 0:
            continue

        latest = int(frame["latest"])
        from ats.fusion.tide_discovery import stock_catch_timeline
        rankings, _first, entered = stock_catch_timeline(frame, limit=15)

        base_slots = sorted({int(s) for s in sample_slots if 0 <= int(s) <= latest} | {latest})
        picked = set(base_slots)
        top5_slots: List[int] = []
        seen_top5 = set()
        if entered is not None and len(entered):
            for stk_idx in np.flatnonzero((entered >= 0) & (entered <= latest)):
                es = int(entered[stk_idx])
                if es not in seen_top5 and es < len(rankings) and stk_idx in rankings[es][:5]:
                    seen_top5.add(es)
                    top5_slots.append(es)
            added_extra = 0
            for es in sorted(top5_slots):
                if added_extra >= 5 or len(picked) >= 12:
                    break
                if all(abs(es - ex) >= 8 for ex in picked):
                    picked.add(es)
                    added_extra += 1
        slots = sorted(picked)
        hp_map = _load_historical_hot_pool_map(day, resolved_hp_dir) if include_hot_pool else {}

        with eng._lock:
            eng.hot_pool_stocks = hp_map
            eng.hot_pool_day = day if hp_map else ""
            eng.hot_pool_ts = float(frame["start"]) + int(frame["minutes"][latest]) * 60 + 59 if hp_map else 0.0
            eng.dragon_stocks = {}
            eng.ladder_stocks = {}

        for s in slots:
            if callable(cancel_check) and cancel_check():
                break
            slot_ts = float(frame["start"]) + int(frame["minutes"][s]) * 60 + 59
            top_ids = rankings[s] if s < len(rankings) else ()
            res = eng.update_tide_frame(
                frame,
                s,
                is_replay=False,
                now=slot_ts,
                allow_disk_hot_pool=False,
                allow_backfill=True,
                precomputed_top_ids=top_ids,
            )
            rotation_count += len(res.get("rotation_events", ()))

        processed_days.append(day)
        if callable(progress_cb):
            try:
                progress_cb(idx, total_days, day)
            except Exception:
                pass
        if own_source and hasattr(source, "prune_day_models"):
            try:
                source.prune_day_models()
            except Exception:
                pass

    eng.ledger.flush()
    stats = eng.get_stats(processed_days[-1] if processed_days else "")
    top_rows = eng.get_tracked_rows(only_strong=True)[:5]
    return {
        "status": "ok",
        "days": processed_days,
        "tracked_total": stats.get("total", 0),
        "active_strong": stats.get("active_strong", 0),
        "multiday_count": stats.get("multiday_count", 0),
        "win_rate": stats.get("win_rate", 0.0),
        "avg_return_pct": stats.get("avg_return_pct", 0.0),
        "strong_wave_count": stats.get("strong_wave_count", 0),
        "multi_resonance_count": stats.get("multi_resonance_count", 0),
        "rotation_count": rotation_count,
        "top_leaders": [
            {
                "code": r["code"],
                "name": r["name"],
                "cum_return_pct": r["cum_return_pct"],
                "days_tracked": r["days_tracked"],
                "gradient_label": r["gradient_label"],
            }
            for r in top_rows
        ],
        "summary_text": stats.get("summary_text", ""),
    }
