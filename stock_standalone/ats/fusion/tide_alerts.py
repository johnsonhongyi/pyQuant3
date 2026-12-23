# -*- coding: utf-8 -*-
"""ATS 主线程轻量增量读取潮汐 V3 盘口影子确认事件并触发 AlertNotifier 弹窗。

不依赖潮汐 3D 窗口是否打开；默认跳过启动前历史记录、回放与超过 25 秒的过期事件。
若 TK 侧 tide_voice 已接管播报，则以 silent=True 仅弹窗不重复发声。
"""
from __future__ import annotations

import glob
import json
import os
import time
from typing import Callable, Optional

from ats.fusion.adapter import in_trading_session, today_str
from ats.fusion.source_identity import is_replay_record


def eligible_tide_alert(record: dict, day: str, now: float) -> bool:
    """只允许当日、非回放、新鲜（<=25s）的潮汐盘口影子确认事件弹窗。"""
    if not isinstance(record, dict):
        return False
    if is_replay_record(record) or record.get("trade_date") != day:
        return False
    if record.get("signal_kind") != "V3_SHADOW_SHADOW_ENTRY":
        return False
    if not record.get("event_id") or not record.get("code"):
        return False
    try:
        age = float(now) - float(record.get("ts") or 0.0)
    except (TypeError, ValueError):
        return False
    return 0.0 <= age <= 25.0


class TideAlertPoller:
    """增量读取 spool JSONL 中的盘口影子确认，按 event_id 每日去重并协调防重音。"""

    def __init__(self, sink: Callable[..., None], spool_dir: Optional[str] = None):
        self._sink = sink
        self._spool_dir = spool_dir
        self._offsets: dict[str, int] = {}
        self._day = ""
        self._seen_events: set[str] = set()
        self._voice_queued: set[str] = set()
        self._voice_claimed: set[str] = set()
        self._voice_failed: set[str] = set()
        self._deferred_records: dict[str, dict] = {}
        self._queued_defer_sec: float = 6.0

    def _resolve_spool_dir(self) -> str:
        if self._spool_dir is not None:
            return self._spool_dir
        from sys_utils import get_app_root
        return os.path.join(get_app_root(), "logs", "signal_tracking", "spool")

    def _paths(self, day: str) -> tuple[list[str], list[str]]:
        spool_dir = self._resolve_spool_dir()
        if not os.path.isdir(spool_dir):
            return [], []
        all_files = sorted(glob.glob(os.path.join(spool_dir, f"spool_*_{day}.jsonl")))
        voice_paths = [p for p in all_files if "tide_voice" in os.path.basename(p)]
        signal_paths = [p for p in all_files if "tide_voice" not in os.path.basename(p)]
        return voice_paths, signal_paths

    def _read_new_lines(self, path: str) -> list[dict]:
        try:
            size = os.path.getsize(path)
            if path not in self._offsets:
                # 首次接入只看尾部窗口，历史记录交由 25 秒新鲜度门禁过滤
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
            self._seen_events.clear()
            self._voice_queued.clear()
            self._voice_claimed.clear()
            self._voice_failed.clear()
            self._deferred_records.clear()

        voice_paths, signal_paths = self._paths(day)
        # 1. 先消费语音回执 spool：两阶段协议消除双重播报与误静音竞态
        #    - QUEUED: 短暂挂起等待 1~2 轮 (<=6s) 看 TK 是否真正 START 或 CANCELLED
        #    - START / SUCCESS: 确认 TK 已开播，ATS 置 silent=True 防重音
        #    - CANCELLED / TIMEOUT / FAILED: 确认 TK 未播，ATS 立即以 silent=False 补发
        for vpath in voice_paths:
            for rec in self._read_new_lines(vpath):
                if rec.get("source") == "tide_voice" and rec.get("priority_tier") == "VOICE_RECEIPT":
                    detail = rec.get("detail") or {}
                    sig_id = detail.get("signal_event_id")
                    if not sig_id:
                        continue
                    sig_id_s = str(sig_id)
                    sk = str(rec.get("signal_kind") or "")
                    if sk == "QUEUED":
                        if sig_id_s not in self._voice_claimed and sig_id_s not in self._voice_failed:
                            self._voice_queued.add(sig_id_s)
                    elif sk in ("START", "SUCCESS"):
                        self._voice_claimed.add(sig_id_s)
                        self._voice_queued.discard(sig_id_s)
                        self._voice_failed.discard(sig_id_s)
                    elif sk in ("CANCELLED", "TIMEOUT", "FAILED"):
                        self._voice_claimed.discard(sig_id_s)
                        self._voice_queued.discard(sig_id_s)
                        self._voice_failed.add(sig_id_s)

        # 2. 合并暂存记录与新读取的潮汐盘口影子确认事件
        pending_batch: list[dict] = list(self._deferred_records.values())
        for spath in signal_paths:
            pending_batch.extend(self._read_new_lines(spath))

        count = 0
        for rec in pending_batch:
            event_id = str(rec.get("event_id") or "")
            if not eligible_tide_alert(rec, day, now):
                if event_id:
                    self._deferred_records.pop(event_id, None)
                continue
            if event_id in self._seen_events:
                self._deferred_records.pop(event_id, None)
                continue
            try:
                age = float(now) - float(rec.get("ts") or 0.0)
            except (TypeError, ValueError):
                age = 0.0
            if (
                event_id in self._voice_queued
                and event_id not in self._voice_claimed
                and event_id not in self._voice_failed
                and age < self._queued_defer_sec
            ):
                self._deferred_records[event_id] = rec
                continue
            self._deferred_records.pop(event_id, None)
            self._seen_events.add(event_id)
            det = rec.get("detail") or {}
            pct_val = None
            for raw_p in (det.get("pct"), rec.get("pct"), det.get("day_pct")):
                if raw_p is not None:
                    try:
                        pct_val = float(raw_p)
                        break
                    except (TypeError, ValueError):
                        pass
            if pct_val is None:
                prev_c = det.get("prev_close") or det.get("last_close")
                px = det.get("ask1") or rec.get("price")
                try:
                    if prev_c and float(prev_c) > 0 and px and float(px) > 0:
                        pct_val = (float(px) / float(prev_c) - 1.0) * 100.0
                except (TypeError, ValueError):
                    pass
            is_chasing_v3 = pct_val is not None and pct_val >= 6.0
            silent = (event_id in self._voice_claimed) or is_chasing_v3
            self._sink(rec, silent=silent)
            count += 1
        return count
