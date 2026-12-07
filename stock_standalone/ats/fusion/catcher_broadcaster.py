# -*- coding: utf-8 -*-
"""ats/fusion/catcher_broadcaster.py — 潮汐捕手、梯度热榜与多日跟踪持续语音弹窗与板块轮转播报引擎。

通道覆盖：
1. FIRST_CATCH: 当日第一时间挖掘到 G2+ 留强标的；
2. GRADIENT_UPGRADE: 多维共振或信号梯度跃升（如 G2->G3, G3->G4）；
3. MULTIDAY_CONTINUE: 多日优势股（如光迅科技）次日/多日持续走强与盈利推进播报；
4. HOT_RANK_ROTATION: 每日强度热榜与捕手留强池环形持续轮播；
5. SECTOR_ROTATION / SECTOR_IGNITE: 板块轮转切换与新主线起势语音报警。

所有消息均使用纯中文自然语言（无下划线与英文代码），只做人工观察提示，绝不触发自动交易。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from ats.fusion.adapter import in_trading_session, today_str
from ats.fusion.catcher_alignment import CatcherAlignmentEngine, GRADIENT_LABELS

log = logging.getLogger(__name__)


class CatcherBroadcaster:
    """统一捕手持续播报与板块轮转语音弹窗调度器（单例）。"""

    _instance: Optional["CatcherBroadcaster"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "CatcherBroadcaster":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(
        self,
        *,
        notifier_provider: Optional[Callable[[], Any]] = None,
        bypass_session_check: bool = False,
    ):
        self._lock = threading.RLock()
        self._notifier_provider = notifier_provider
        self.bypass_session_check = bool(bypass_session_check)
        self._day: str = ""
        self._last_stock_cd: Dict[str, float] = {}
        self._last_rotation_global_ts: float = 0.0
        self._rotation_cursor: int = 0
        self._last_multiday_step: Dict[str, int] = {}

    def _get_notifier(self) -> Any:
        if self._notifier_provider is not None:
            return self._notifier_provider()
        from ats.alert_notifier import AlertNotifier
        return AlertNotifier.get_instance()

    @staticmethod
    def _voice_enabled_for(source: str) -> bool:
        try:
            if source == "梯度热榜":
                from ats.ui.fusion_ladder_dialog import is_hot_pool_notification_enabled
                return bool(is_hot_pool_notification_enabled())
            from ats.ui.market_tide_dialog import is_tide_voice_alert_enabled
            return bool(is_tide_voice_alert_enabled())
        except Exception:
            return True

    def _reset_if_new_day(self, day: str) -> None:
        if day and day != self._day:
            self._day = day
            self._last_stock_cd.clear()
            self._last_rotation_global_ts = 0.0
            self._rotation_cursor = 0
            self._last_multiday_step.clear()

    def _dispatch(
        self,
        *,
        code: str,
        name: str,
        reason: str,
        score: float,
        source: str,
        win_rate: str,
        parent: Any,
        now_ts: float,
        is_high_priority: bool = False,
        is_force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        notifier = self._get_notifier()
        if notifier is None:
            return None
        q_len = len(getattr(notifier, "_notify_queue", ()) or ())
        if q_len >= 3 and not is_high_priority:
            return None
        silent = not self._voice_enabled_for(source)
        try:
            res = notifier.notify_special_signal(
                code=str(code).zfill(6),
                name=str(name or code),
                reason=str(reason),
                score=float(score),
                win_rate=win_rate,
                parent=parent,
                is_force=bool(is_force),
                source=source,
                alert_only=True,
                silent=silent,
            )
            if res is False:
                return None
        except Exception:
            log.debug("[CatcherBroadcaster] 投递弹窗失败: %s", code, exc_info=True)
            return None
        return {
            "code": str(code).zfill(6),
            "name": str(name or code),
            "reason": str(reason),
            "score": float(score),
            "source": source,
            "silent": silent,
            "ts": now_ts,
        }

    def process_updates(
        self,
        rotation_events: List[Dict[str, Any]],
        stock_transitions: List[Dict[str, Any]],
        engine: Optional[CatcherAlignmentEngine] = None,
        *,
        now: Optional[float] = None,
        parent: Any = None,
        is_force: bool = False,
    ) -> List[Dict[str, Any]]:
        now_ts = float(now if now is not None else time.time())
        if not self.bypass_session_check and not in_trading_session(now_ts):
            return []
        day = today_str(now_ts)
        eng = engine or CatcherAlignmentEngine.get_instance()
        sent: List[Dict[str, Any]] = []

        with self._lock:
            self._reset_if_new_day(day)

            # 1. 板块轮转与新主线起势语音报警（最高优先级）
            for evt in (rotation_events or ()):
                new_sec = str(evt.get("new_sector") or "")
                lead_code = str(evt.get("lead_code") or "000001").zfill(6)
                lead_name = str(evt.get("lead_name") or new_sec)
                fs = float(evt.get("follow_strength") or 0.0)
                msg = str(evt.get("message") or "").strip()
                if not new_sec or not msg:
                    continue
                kind_tag = "板块轮转" if evt.get("kind") == "SECTOR_ROTATION" else "新主线起势"
                reason = f"【{kind_tag}】新主线:{new_sec} | 强度{fs:.0f} | {msg} | 仅供人工观察"
                record = self._dispatch(
                    code=lead_code,
                    name=f"{kind_tag}·{new_sec}",
                    reason=reason,
                    score=95.0,
                    source="潮汐板块轮转",
                    win_rate="板块轮转",
                    parent=parent,
                    now_ts=now_ts,
                    is_high_priority=True,
                    is_force=is_force,
                )
                if record is not None:
                    record["kind"] = evt.get("kind")
                    sent.append(record)

            # 2. 个股首次挖掘 / 多维共振升级 / 多日持续跟踪播报 / 高梯度去弱淘汰预警
            for trans in (stock_transitions or ()):
                code = str(trans.get("code") or "").zfill(6)
                item = eng.ledger.get(code)
                if item is None:
                    continue
                item_bc_ts = float(getattr(item, "last_broadcast_ts", 0.0) or 0.0)
                same_day_bc = item_bc_ts if (item_bc_ts > 0 and today_str(item_bc_ts) == day) else 0.0
                last_cd = max(self._last_stock_cd.get(code, 0.0), same_day_bc)
                sec_name = item.current_sector or "主线板块"
                fs = item.sector_follow_strength
                grad_cn = GRADIENT_LABELS.get(item.gradient, item.gradient_label)

                if trans.get("evicted_from_strong") and int(trans.get("prev_gradient", 0)) >= 3:
                    if now_ts - last_cd < 900.0:
                        continue
                    prev_grad = GRADIENT_LABELS.get(int(trans.get("prev_gradient", 3)), "高梯度")
                    evict_rsn = str(item.evict_reason or "板块走弱或破位").replace("_", " ")
                    reason = (
                        f"去弱淘汰预警，{item.name}({code})由{prev_grad}转弱跌出留强池，"
                        f"原因{evict_rsn}，当前累计浮盈{item.cum_return_pct:+.1f}%，"
                        f"回撤{item.drawdown_from_peak_pct:.1f}%，注意锁盈防守"
                    )
                    rec = self._dispatch(
                        code=code,
                        name=item.name,
                        reason=reason,
                        score=91.0,
                        source="多日捕手",
                        win_rate="去弱预警",
                        parent=parent,
                        now_ts=now_ts,
                        is_high_priority=True,
                        is_force=is_force,
                    )
                    if rec is not None:
                        rec["kind"] = "WEAK_EVICT_WARN"
                        self._last_stock_cd[code] = now_ts
                        eng.ledger.mark_broadcast(code, "WEAK_EVICT_WARN", now_ts)
                        sent.append(rec)
                    continue

                if not item.strong_keep or item.gradient < 2:
                    continue

                if trans.get("is_new_multiday_carry_today") and item.days_tracked >= 2:
                    if now_ts - last_cd < 600.0:
                        continue
                    reason = (
                        f"多日主升持续跟踪第{item.days_tracked}日，{item.name}({code})，"
                        f"累计浮盈{item.cum_return_pct:+.1f}%，今日涨幅{item.last_seen_pct:+.1f}%，"
                        f"所属{sec_name}板块强度{fs:.0f}，信号梯度{grad_cn}，{item.profit_state}"
                    )
                    rec = self._dispatch(
                        code=code,
                        name=item.name,
                        reason=reason,
                        score=90.0 if item.gradient >= 4 else 86.0,
                        source="多日捕手",
                        win_rate=f"跟踪{item.days_tracked}日",
                        parent=parent,
                        now_ts=now_ts,
                        is_high_priority=(item.gradient >= 4),
                        is_force=is_force,
                    )
                    if rec is not None:
                        rec["kind"] = "MULTIDAY_CONTINUE"
                        self._last_stock_cd[code] = now_ts
                        eng.ledger.mark_broadcast(code, "MULTIDAY_CONTINUE", now_ts)
                        sent.append(rec)
                elif trans.get("is_first_catch_today"):
                    if now_ts - last_cd < 600.0:
                        continue
                    src = "梯度热榜" if item.first_catch_source == "hot_pool" else "潮汐捕手"
                    reason = (
                        f"第一时间挖掘，{item.name}晋级{grad_cn}，所属{sec_name}板块强度{fs:.0f}，"
                        f"共振{item.resonance_badge}，现价{item.last_seen_price:.2f}元，涨幅{item.last_seen_pct:+.1f}%"
                    )
                    rec = self._dispatch(
                        code=code,
                        name=item.name,
                        reason=reason,
                        score=88.0 if item.gradient >= 3 else 82.0,
                        source=src,
                        win_rate=grad_cn,
                        parent=parent,
                        now_ts=now_ts,
                        is_high_priority=(item.gradient >= 3),
                        is_force=is_force,
                    )
                    if rec is not None:
                        rec["kind"] = "FIRST_CATCH"
                        self._last_stock_cd[code] = now_ts
                        eng.ledger.mark_broadcast(code, "FIRST_CATCH", now_ts)
                        sent.append(rec)
                elif trans.get("gradient_upgraded") or trans.get("new_sources_added"):
                    if now_ts - last_cd < 480.0:
                        continue
                    reason = (
                        f"多维共振升级，{item.name}升至{grad_cn}，{item.resonance_badge}，"
                        f"累计浮盈{item.cum_return_pct:+.1f}%，{sec_name}板块强度{fs:.0f}，{item.profit_state}"
                    )
                    rec = self._dispatch(
                        code=code,
                        name=item.name,
                        reason=reason,
                        score=92.0 if item.gradient >= 4 else 87.0,
                        source="潮汐捕手",
                        win_rate=grad_cn,
                        parent=parent,
                        now_ts=now_ts,
                        is_high_priority=(item.gradient >= 4),
                        is_force=is_force,
                    )
                    if rec is not None:
                        rec["kind"] = "GRADIENT_UPGRADE"
                        self._last_stock_cd[code] = now_ts
                        eng.ledger.mark_broadcast(code, "GRADIENT_UPGRADE", now_ts)
                        sent.append(rec)
        return sent

    def tick_hot_rank_broadcast(
        self,
        engine: Optional[CatcherAlignmentEngine] = None,
        *,
        now: Optional[float] = None,
        parent: Any = None,
        global_interval_sec: float = 60.0,
        stock_cooldown_sec: float = 900.0,
        is_force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """每日强度热榜与捕手留强池环形持续播报：确保强股和多日优势股全程跟进。"""
        now_ts = float(now if now is not None else time.time())
        if not self.bypass_session_check and not in_trading_session(now_ts):
            return None
        day = today_str(now_ts)
        eng = engine or CatcherAlignmentEngine.get_instance()

        with self._lock:
            self._reset_if_new_day(day)
            if (now_ts - self._last_rotation_global_ts) < global_interval_sec:
                return None

            rows = eng.get_tracked_rows(only_strong=True)
            pool = [
                r for r in rows
                if int(r.get("gradient", 0)) >= 3 or (int(r.get("days_tracked", 1)) >= 2 and float(r.get("cum_return_pct", 0.0)) >= 3.0)
            ][:12]
            if not pool:
                return None

            n = len(pool)
            picked = None
            picked_idx = -1
            for step in range(n):
                idx = (self._rotation_cursor + step) % n
                cand = pool[idx]
                code = str(cand["code"]).zfill(6)
                last_cd = max(self._last_stock_cd.get(code, 0.0), float(cand.get("last_broadcast_ts", 0.0)))
                # 若多日股突破 3/6/9% 整数台阶可缩短半数冷却
                step_level = int(max(0.0, float(cand.get("last_seen_pct", 0.0))) // 3)
                prev_step = self._last_multiday_step.get(code, 0)
                eff_cd = stock_cooldown_sec * 0.45 if step_level > prev_step and step_level >= 1 else stock_cooldown_sec
                if (now_ts - last_cd) >= eff_cd:
                    picked = cand
                    picked_idx = idx
                    self._last_multiday_step[code] = step_level
                    break
            if picked is None:
                return None

            self._rotation_cursor = (picked_idx + 1) % n
            code = str(picked["code"]).zfill(6)
            name = str(picked.get("name") or code)
            days_tracked = int(picked.get("days_tracked", 1))
            cum_ret = float(picked.get("cum_return_pct", 0.0))
            day_pct = float(picked.get("last_seen_pct", 0.0))
            sec = str(picked.get("current_sector") or "主线板块")
            fs = float(picked.get("sector_follow_strength", 0.0))
            grad_cn = str(picked.get("gradient_label") or "G3 共振确认")
            profit_state = str(picked.get("profit_state") or "")
            res_badge = str(picked.get("resonance_badge") or "潮汐")

            if days_tracked >= 2:
                src = "多日捕手"
                reason = (
                    f"每日强度跟踪第{days_tracked}日，{name}({code})，累计浮盈{cum_ret:+.1f}%，"
                    f"今日涨幅{day_pct:+.1f}%，{profit_state}，{sec}板块强度{fs:.0f}，{res_badge}"
                )
            else:
                src = "潮汐捕手"
                reason = (
                    f"强度热榜持续播报，{name}({code}) {grad_cn}，现价{float(picked.get('last_seen_price', 0)):.2f}元，"
                    f"涨幅{day_pct:+.1f}%，累计浮盈{cum_ret:+.1f}%，{sec}强度{fs:.0f}"
                )

            rec = self._dispatch(
                code=code,
                name=name,
                reason=reason,
                score=86.0 if int(picked.get("gradient", 0)) >= 4 else 82.0,
                source=src,
                win_rate=profit_state or grad_cn,
                parent=parent,
                now_ts=now_ts,
                is_high_priority=False,
                is_force=is_force,
            )
            if rec is not None:
                rec["kind"] = "HOT_RANK_ROTATION"
                self._last_stock_cd[code] = now_ts
                self._last_rotation_global_ts = now_ts
                eng.ledger.mark_broadcast(code, "HOT_RANK_ROTATION", now_ts)
            return rec
