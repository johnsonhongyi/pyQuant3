# -*- coding: utf-8 -*-
"""ATS 主线程轻量增量读取梯度热榜 spool 事件并精选正期望 P1 信号弹窗。

不依赖 FusionLadderDialog 是否打开；默认跳过启动前历史记录、回放与超过 25 秒的过期事件。
基于 2026-12-04 ~ 2026-12-23 实盘收益率统计，仅放行正期望或低吸承接子类：
  - PROMOTED_TO_CORE_LEADER (T1c=+1.22%, PF=1.52)
  - FIRST_OBSERVED_BOTTOM (T1c=+0.58%, WR=55.1%, PF=1.78)
  - OPEN_LOW_VWAP_CONFIRMED (仅非追高 entry_pct < 5.0%)
  - FIRST_OBSERVED_TREND (仅低开承接 entry_pct < 0.0%, T1c=+1.87%, WR=64.3%, PF=2.86)
REARMED (T1c=-1.48%, PF=0.44) 不在主窗主动播报。
"""
from __future__ import annotations

import glob
import json
import os
import threading
import time
from typing import Callable, Optional

from ats.fusion.adapter import in_trading_session, today_str
from ats.fusion.source_identity import is_replay_record

_HOT_POOL_UI_CLAIM_LOCK = threading.Lock()
_HOT_POOL_UI_CLAIM_DAY = ""
_HOT_POOL_UI_CLAIMED_PULSE: set[tuple[str, str, str, str]] = set()
_HOT_POOL_UI_CLAIMED_KIND_TS: dict[tuple[str, str, str], float] = {}


def claim_hot_pool_ui_alert(
    day: str,
    code: str,
    transition: str,
    pulse_id: str = "",
    *,
    now: Optional[float] = None,
    ttl_sec: float = 300.0,
) -> bool:
    """进程内共享去重：确保 HotPoolAlertPoller 与 FusionLadderDialog 绝不双弹双播。"""
    global _HOT_POOL_UI_CLAIM_DAY
    now_ts = float(time.time() if now is None else now)
    day_s = str(day or today_str(now_ts)).strip()
    code6 = str(code or "").strip().zfill(6)
    trans_s = str(transition or "").strip()
    pid_s = str(pulse_id or "").strip()
    if not code6 or not trans_s:
        return True
    with _HOT_POOL_UI_CLAIM_LOCK:
        if day_s != _HOT_POOL_UI_CLAIM_DAY:
            _HOT_POOL_UI_CLAIM_DAY = day_s
            _HOT_POOL_UI_CLAIMED_PULSE.clear()
            _HOT_POOL_UI_CLAIMED_KIND_TS.clear()
        if pid_s:
            p_key = (day_s, code6, trans_s, pid_s)
            if p_key in _HOT_POOL_UI_CLAIMED_PULSE:
                return False
        k_key = (day_s, code6, trans_s)
        last_ts = _HOT_POOL_UI_CLAIMED_KIND_TS.get(k_key, 0.0)
        if last_ts > 0.0 and (now_ts - last_ts) < float(ttl_sec):
            return False
        if pid_s:
            _HOT_POOL_UI_CLAIMED_PULSE.add((day_s, code6, trans_s, pid_s))
        _HOT_POOL_UI_CLAIMED_KIND_TS[k_key] = now_ts
        return True


def reset_hot_pool_ui_claims_for_testing() -> None:
    """清空进程内 HotPool UI 去重表，仅供单测隔离使用。"""
    global _HOT_POOL_UI_CLAIM_DAY
    with _HOT_POOL_UI_CLAIM_LOCK:
        _HOT_POOL_UI_CLAIM_DAY = ""
        _HOT_POOL_UI_CLAIMED_PULSE.clear()
        _HOT_POOL_UI_CLAIMED_KIND_TS.clear()


def _extract_entry_pct(record: dict) -> Optional[float]:
    detail = record.get("detail") or {}
    for raw in (detail.get("pct"), detail.get("percent"), record.get("pct")):
        if raw is not None:
            try:
                return float(raw)
            except (TypeError, ValueError):
                pass
    return None


def eligible_hot_pool_alert(record: dict, day: str, now: float) -> bool:
    """只允许当日、非回放、新鲜（<=25s）且命中实证正期望子类的 HotPool P1_ACTION 弹窗。"""
    if not isinstance(record, dict):
        return False
    if is_replay_record(record) or record.get("trade_date") != day:
        return False
    if record.get("source") != "hot_pool" or record.get("priority_tier") != "P1_ACTION":
        return False
    if not record.get("code"):
        return False
    detail = record.get("detail") or {}
    if detail.get("notification_suppressed"):
        return False
    try:
        age = float(now) - float(record.get("ts") or 0.0)
    except (TypeError, ValueError):
        return False
    if not (0.0 <= age <= 25.0):
        return False

    sk = str(record.get("signal_kind") or "").strip()
    pct = _extract_entry_pct(record)
    if sk in ("PROMOTED_TO_CORE_LEADER", "FIRST_OBSERVED_BOTTOM"):
        return True
    if sk == "OPEN_LOW_VWAP_CONFIRMED":
        return (pct is None) or (pct < 5.0)
    if sk == "FIRST_OBSERVED_TREND":
        return (pct is not None) and (pct < 0.0)
    return False


class HotPoolAlertPoller:
    """增量读取 spool_ats_{day}.jsonl 中的精选 HotPool P1 信号，按 (day, code, kind) 去重。"""

    def __init__(self, sink: Callable[[dict], None], spool_dir: Optional[str] = None):
        self._sink = sink
        self._spool_dir = spool_dir
        self._offsets: dict[str, int] = {}
        self._day = ""
        self._seen: set[tuple[str, str, str]] = set()

    def _resolve_spool_dir(self) -> str:
        if self._spool_dir is not None:
            return self._spool_dir
        from sys_utils import get_app_root
        return os.path.join(get_app_root(), "logs", "signal_tracking", "spool")

    def _paths(self, day: str) -> list[str]:
        spool_dir = self._resolve_spool_dir()
        if not os.path.isdir(spool_dir):
            return []
        return sorted(glob.glob(os.path.join(spool_dir, f"spool_ats_{day}.jsonl")))

    def _read_new_lines(self, path: str) -> list[dict]:
        try:
            size = os.path.getsize(path)
            if path not in self._offsets:
                self._offsets[path] = max(0, size - 262144)
            if size < self._offsets[path]:
                self._offsets[path] = 0
            if size <= self._offsets[path]:
                return []
            with open(path, "rb") as f:
                f.seek(self._offsets[path])
                blob = f.read(262144)
                end = f.tell()
            if not blob:
                return []
            complete = blob.rfind(b"\n")
            if complete < 0:
                return []
            self._offsets[path] = end - (len(blob) - complete - 1)
        except OSError:
            return []

        records = []
        for line in blob[:complete].splitlines():
            try:
                rec = json.loads(line)
                if isinstance(rec, dict):
                    records.append(rec)
            except Exception:
                continue
        return records

    def poll(self, now: Optional[float] = None) -> int:
        now = float(time.time() if now is None else now)
        if not in_trading_session(now):
            return 0
        day = today_str(now)
        if day != self._day:
            self._day = day
            self._offsets.clear()
            self._seen.clear()

        count = 0
        for path in self._paths(day):
            for rec in self._read_new_lines(path):
                if not eligible_hot_pool_alert(rec, day, now):
                    continue
                code = str(rec.get("code") or "").strip().zfill(6)
                sk = str(rec.get("signal_kind") or "").strip()
                key = (day, code, sk)
                if key in self._seen:
                    continue
                self._seen.add(key)
                self._sink(rec)
                count += 1
        return count
