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
from typing import Any, Callable, Dict, List, Optional, Tuple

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
        enable_convergence_hub: Optional[bool] = None,
    ):
        self._lock = threading.RLock()
        self._notifier_provider = notifier_provider
        self.bypass_session_check = bool(bypass_session_check)
        self.enable_convergence_hub = (
            bool(enable_convergence_hub)
            if enable_convergence_hub is not None
            else (not self.bypass_session_check)
        )
        self._day: str = ""
        self._last_stock_cd: Dict[str, float] = {}
        self._last_rotation_global_ts: float = 0.0
        self._rotation_cursor: int = 0
        self._last_multiday_step: Dict[str, int] = {}
        self._last_ebb_cd: Dict[Tuple[str, str], float] = {}
        self._last_ecology_cd: Dict[str, float] = {}
        self._last_v3_kinetic_cd: Dict[Tuple[str, str], float] = {}
        self._last_exhaustion_cd: Dict[Tuple[str, str], float] = {}
        self._last_main_uptrend_cd: Dict[Tuple[str, str], float] = {}
        self._channel_counts: Dict[str, int] = {}
        self._last_non_p0_dispatch_ts: float = 0.0
        self._last_any_dispatch_ts: float = 0.0
        self._suppressed_counts: Dict[str, int] = {}
        # 跨帧群体退潮抑制表（与 GROUP_EBB_WARN 600s 冷却对齐，覆盖板块名与自选成员代码）
        self._group_ebb_suppressed_sectors: Dict[str, float] = {}
        self._group_ebb_suppressed_codes: Dict[str, float] = {}
        # 延迟补发缓冲区：保存因批配额/15s节流/队列繁忙被暂缓的高价值买点（TTL=180s, 上限12）
        self._pending_buy_candidates: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
        # 被拒/溢流后的短退避表 (code, kind) -> ts，杜绝 3s 定时器空转刷爆 OVERFLOW
        self._last_reject_backoff: Dict[Tuple[str, str], float] = {}

    def _get_notifier(self) -> Any:
        if self._notifier_provider is not None:
            return self._notifier_provider()
        from ats.alert_notifier import AlertNotifier
        return AlertNotifier.get_instance()

    @staticmethod
    def _voice_enabled_for(source: str) -> bool:
        try:
            if source == "TDX自选监控":
                from ats.fusion.tide_exhaustion_sprint import is_watchlist_exit_voice_enabled
                return bool(is_watchlist_exit_voice_enabled())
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
            self._last_ebb_cd.clear()
            self._last_ecology_cd.clear()
            self._last_v3_kinetic_cd.clear()
            self._last_exhaustion_cd.clear()
            self._last_main_uptrend_cd.clear()
            self._channel_counts.clear()
            self._last_non_p0_dispatch_ts = 0.0
            self._last_any_dispatch_ts = 0.0
            self._suppressed_counts.clear()
            self._group_ebb_suppressed_sectors.clear()
            self._group_ebb_suppressed_codes.clear()
            self._pending_buy_candidates.clear()
            self._last_reject_backoff.clear()

    @staticmethod
    def _is_sealed_limit_up(code: str, day_pct: float) -> bool:
        c = str(code or "").strip().zfill(6)
        if c.startswith(("30", "68")):
            return float(day_pct) >= 19.6
        if c.startswith(("43", "83", "87", "92")):
            return float(day_pct) >= 29.6
        return float(day_pct) >= 9.6

    def _stash_pending_buy(self, key: Tuple[str, str], now_ts: float, entry: Dict[str, Any]) -> None:
        # 保留首次被暂缓的时间戳，防止 180s TTL 被后续周期无限续期
        existing = self._pending_buy_candidates.get(key)
        orig_ts = existing[0] if existing is not None else now_ts
        self._pending_buy_candidates[key] = (orig_ts, dict(entry))
        if len(self._pending_buy_candidates) > 12:
            oldest_key = min(self._pending_buy_candidates.items(), key=lambda kv: kv[1][0])[0]
            self._pending_buy_candidates.pop(oldest_key, None)

    def _bump_suppressed(self, kind: str) -> None:
        self._suppressed_counts[kind] = self._suppressed_counts.get(kind, 0) + 1

    def _bump_channel(self, kind: str) -> None:
        self._channel_counts[kind] = self._channel_counts.get(kind, 0) + 1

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
        telemetry: Optional[Dict[str, Any]] = None,
        pre_converged: bool = False,
    ) -> Optional[Dict[str, Any]]:
        notifier = self._get_notifier()
        if notifier is None:
            return None
        q_len = len(getattr(notifier, "_notify_queue", ()) or ())
        if q_len >= 3 and not is_high_priority:
            return None
        # 仅非高优信号在队列 >=6 时提前拒收；Tier 0/P1 高优警报放行交由 AlertNotifier 优先级抢占淘汰
        if q_len >= 6 and not is_high_priority and not is_force:
            return None
        silent = not self._voice_enabled_for(source)
        kwargs = dict(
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
        try:
            if telemetry or pre_converged:
                extra_kw: Dict[str, Any] = {}
                if telemetry:
                    extra_kw["telemetry"] = telemetry
                if pre_converged:
                    extra_kw["pre_converged"] = True
                try:
                    res = notifier.notify_special_signal(**kwargs, **extra_kw)
                except TypeError:
                    res = notifier.notify_special_signal(**kwargs)
            else:
                res = notifier.notify_special_signal(**kwargs)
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
        ebb_events: Optional[List[Dict[str, Any]]] = None,
        ecology_handoff_events: Optional[List[Dict[str, Any]]] = None,
        v3_kinetic_events: Optional[List[Dict[str, Any]]] = None,
        exhaustion_sprint_events: Optional[List[Dict[str, Any]]] = None,
        main_uptrend_events: Optional[List[Dict[str, Any]]] = None,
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

            # 1. Tier 0: 板块轮转、新主线起势直发；SECTOR_EBB 归集交由 MacroEbbAggregator 同窗压缩摘要
            raw_macro_ebb_events: List[Dict[str, Any]] = []
            for evt in (rotation_events or ()):
                new_sec = str(evt.get("new_sector") or "")
                lead_code = str(evt.get("lead_code") or "000001").zfill(6)
                fs = float(evt.get("follow_strength") or 0.0)
                msg = str(evt.get("message") or "").strip()
                if not new_sec or not msg:
                    continue
                evt_kind = str(evt.get("kind") or "")
                if evt_kind == "SECTOR_EBB":
                    raw_macro_ebb_events.append(evt)
                    continue
                kind_tag = "板块轮转" if evt_kind == "SECTOR_ROTATION" else "新主线起势"
                reason = f"【{kind_tag}】新主线:{new_sec} | 强度{fs:.0f} | {msg} | 仅供人工观察"
                src_name = "潮汐板块轮转"
                sc_val = 95.0
                wr_val = "板块轮转"
                record = self._dispatch(
                    code=lead_code,
                    name=f"{kind_tag}·{new_sec}",
                    reason=reason,
                    score=sc_val,
                    source=src_name,
                    win_rate=wr_val,
                    parent=parent,
                    now_ts=now_ts,
                    is_high_priority=True,
                    is_force=is_force,
                )
                if record is not None:
                    record["kind"] = evt_kind
                    self._last_any_dispatch_ts = now_ts
                    self._bump_channel(evt_kind)
                    sent.append(record)

            # 1.2 Tier 0: V3 新老潮汐生态接替直发（600s/板块冷却）
            for h_evt in (ecology_handoff_events or ()):
                new_sec = str(h_evt.get("new_sector") or "").strip()
                if not new_sec:
                    continue
                last_hcd = self._last_ecology_cd.get(new_sec, 0.0)
                if (now_ts - last_hcd) < 600.0 and not is_force:
                    self._bump_suppressed("ECOLOGY_HANDOFF")
                    continue
                old_list = [str(x) for x in (h_evt.get("ebbing_sectors") or ()) if x][:2]
                old_txt = "、".join(old_list) if old_list else "老主线"
                cfs = float(h_evt.get("new_compact_fs") or h_evt.get("compact_fs") or 0.0)
                wc = float(h_evt.get("water_conc") or 0.0)
                wc_txt = f"，聚水{wc:.1f}倍" if wc > 0 else ""
                reason = f"新生态接替，{old_txt}退潮，{new_sec}聚水共振接棒，关注强度{cfs:.0f}{wc_txt} | 仅供人工观察"
                lead_code = str(h_evt.get("lead_code") or "000001").zfill(6)
                record = self._dispatch(
                    code=lead_code,
                    name=f"新生态接替·{new_sec}",
                    reason=reason,
                    score=94.0,
                    source="潮汐生态接替",
                    win_rate="生态接替",
                    parent=parent,
                    now_ts=now_ts,
                    is_high_priority=True,
                    is_force=is_force,
                )
                if record is not None:
                    self._last_ecology_cd[new_sec] = now_ts
                    record["kind"] = "ECOLOGY_HANDOFF"
                    self._last_any_dispatch_ts = now_ts
                    self._bump_channel("ECOLOGY_HANDOFF")
                    sent.append(record)

            # 1.5 Tier 0 群体退潮先发，并跨帧记录 600s 内已覆盖板块及成员代码；个股退潮进入候选池排序限流
            ordered_ebbs = sorted(
                (ebb_events or ()),
                key=lambda e: 0 if e.get("kind") == "GROUP_EBB_WARN" else (1 if e.get("kind") == "EBB_BREAK_WARN" else 2),
            )
            # 清理已过期 (>600s) 的跨帧群体退潮抑制记录
            for _sk in [k for k, ts_v in self._group_ebb_suppressed_sectors.items() if (now_ts - ts_v) >= 600.0]:
                self._group_ebb_suppressed_sectors.pop(_sk, None)
            for _ck in [k for k, ts_v in self._group_ebb_suppressed_codes.items() if (now_ts - ts_v) >= 600.0]:
                self._group_ebb_suppressed_codes.pop(_ck, None)

            lt = time.localtime(now_ts)
            is_post_close = (not self.bypass_session_check) and (not is_force) and ((lt.tm_hour * 100 + lt.tm_min) >= 1500)

            has_break_or_group_ebb = False
            # (tier_rank, -gradient, is_sealed_limit, -score, -fs, payload_dict)
            # tier_rank: 0=防守破位(EBB_BREAK_WARN), 1=G4强买/主升, 2=G3共振确认, 3=低优观察/早期预警/去弱淘汰
            candidates: List[Tuple[int, int, int, float, float, Dict[str, Any]]] = []

            for evt in ordered_ebbs:
                if is_post_close:
                    continue
                ekind = str(evt.get("kind") or "")
                if ekind == "GROUP_EBB_WARN":
                    grp_key = str(evt.get("group_key") or evt.get("sector") or "WATCH")
                    sec = str(evt.get("sector") or "主线关注")
                    evt_codes = [str(c).zfill(6) for c in (evt.get("codes") or ()) if str(c).strip()]
                    last_ecd = self._last_ebb_cd.get((grp_key, "GROUP_EBB_WARN"), 0.0)
                    if (now_ts - last_ecd) < 600.0 and not is_force:
                        # 群体退潮冷却期内继续同步刷新成员代码抑制表，防止第 2 帧起个股退潮穿透轰炸
                        if sec and sec != "重点关注主线":
                            self._group_ebb_suppressed_sectors.setdefault(sec, last_ecd)
                        for _ec in evt_codes:
                            self._group_ebb_suppressed_codes.setdefault(_ec, last_ecd)
                        has_break_or_group_ebb = True
                        continue
                    raw_macro_ebb_events.append(evt)
                    if sec and sec != "重点关注主线":
                        self._group_ebb_suppressed_sectors[sec] = now_ts
                    for _ec in evt_codes:
                        self._group_ebb_suppressed_codes[_ec] = now_ts
                    self._last_ebb_cd[(grp_key, "GROUP_EBB_WARN")] = now_ts
                    has_break_or_group_ebb = True
                elif ekind in ("EBB_BREAK_WARN", "EBB_EARLY_WARN"):
                    ecode = str(evt.get("code") or "").zfill(6)
                    if not ecode:
                        continue
                    esec = str(evt.get("sector") or "")
                    sec_sup_ts = self._group_ebb_suppressed_sectors.get(esec, 0.0) if esec else 0.0
                    code_sup_ts = self._group_ebb_suppressed_codes.get(ecode, 0.0)
                    if (sec_sup_ts and (now_ts - sec_sup_ts) < 600.0) or (code_sup_ts and (now_ts - code_sup_ts) < 600.0):
                        self._bump_suppressed(ekind)
                        continue
                    cd_sec = 900.0 if ekind == "EBB_BREAK_WARN" else 1200.0
                    last_ecd = self._last_ebb_cd.get((ecode, ekind), 0.0)
                    if (now_ts - last_ecd) < cd_sec:
                        continue
                    ename = str(evt.get("name") or ecode)
                    vb = float(evt.get("vwap_bias") or 0.0)
                    dp = float(evt.get("day_pct") or 0.0)
                    ebb_rsn = str(evt.get("ebb_reason") or "破均转弱").replace("_", " ")
                    item_e = eng.ledger.get(ecode)
                    e_grad = int(getattr(item_e, "gradient", 0) or 0) if item_e is not None else 0
                    e_fs = float(getattr(item_e, "sector_follow_strength", 0.0) or 0.0) if item_e is not None else 0.0
                    if ekind == "EBB_BREAK_WARN":
                        reason = f"退潮破位警报，{ename}({ecode})跌破均线{vb:+.1f}%，今日涨幅{dp:+.1f}%，{ebb_rsn}，注意及时防守"
                        # 独占 tier_r=0，确保防守破位警报永远优先于 G4 买点信号，不被 Top-2 截断误杀
                        sc, wr, hi, tier_r = 93.0, "破位退潮", True, 0
                        has_break_or_group_ebb = True
                    else:
                        reason = f"高位退潮预警，{ename}({ecode})距均{vb:+.1f}%，{ebb_rsn}，注意分批锁盈"
                        sc, wr, hi, tier_r = 84.0, "锁盈预警", False, 3
                    candidates.append((
                        tier_r, -e_grad, 0, -sc, -e_fs,
                        {
                            "kind": ekind,
                            "code": ecode,
                            "name": ename,
                            "reason": reason,
                            "score": sc,
                            "source": "潮汐退潮预警",
                            "win_rate": wr,
                            "is_high_priority": hi,
                            "is_ebb": True,
                            "is_watched": bool(evt.get("is_watched", False)),
                            "vwap_bias": vb,
                            "mark_ledger": True,
                        },
                    ))

            # 2. 个股首次挖掘 / 梯度跃升 / 多日持续跟踪 / 去弱淘汰 -> 进入优先级候选池
            for trans in (stock_transitions or ()):
                code = str(trans.get("code") or "").zfill(6)
                item = eng.ledger.get(code)
                if item is None:
                    continue
                item_bc_ts = float(getattr(item, "last_broadcast_ts", 0.0) or 0.0)
                same_day_bc = item_bc_ts if (item_bc_ts > 0 and today_str(item_bc_ts) == day) else 0.0
                last_cd = max(self._last_stock_cd.get(code, 0.0), same_day_bc)
                sec_name = item.current_sector or "主线板块"
                fs = float(item.sector_follow_strength or 0.0)
                grad_cn = GRADIENT_LABELS.get(item.gradient, item.gradient_label)

                if trans.get("evicted_from_strong") and int(trans.get("prev_gradient", 0)) >= 3:
                    if is_post_close:
                        continue
                    if now_ts - last_cd < 1800.0 or (now_ts - self._last_ebb_cd.get((code, "EBB_BREAK_WARN"), 0.0)) < 900.0:
                        continue
                    if has_break_or_group_ebb and not is_force:
                        self._bump_suppressed("WEAK_EVICT_WARN")
                        continue
                    prev_g_val = int(trans.get("prev_gradient", 3))
                    prev_grad = GRADIENT_LABELS.get(prev_g_val, "高梯度")
                    evict_rsn = str(item.evict_reason or "板块走弱或破位").replace("_", " ")
                    reason = (
                        f"去弱淘汰预警，{item.name}({code})由{prev_grad}转弱跌出留强池，"
                        f"原因{evict_rsn}，当前累计浮盈{item.cum_return_pct:+.1f}%，"
                        f"回撤{item.drawdown_from_peak_pct:.1f}%，注意锁盈防守"
                    )
                    sc_val = 84.0 + min(4.0, max(0.0, float(prev_g_val - 3) * 2.0))
                    candidates.append((
                        3, -prev_g_val, 0, -sc_val, -fs,
                        {
                            "kind": "WEAK_EVICT_WARN",
                            "code": code,
                            "name": item.name,
                            "reason": reason,
                            "score": sc_val,
                            "source": "多日捕手",
                            "win_rate": "去弱预警",
                            "is_high_priority": False,
                            "is_ebb": False,
                            "mark_ledger": True,
                        },
                    ))
                    continue

                if not item.strong_keep or item.gradient < 2:
                    continue

                sealed_flag = 1 if self._is_sealed_limit_up(code, float(item.last_seen_pct or 0.0)) else 0
                actionable_tag = "【已封板观察】" if sealed_flag else "【可操作窗口】"

                if trans.get("is_new_multiday_carry_today") and item.days_tracked >= 2:
                    if now_ts - last_cd < 600.0 or item.gradient < 3:
                        continue
                    reason = (
                        f"多日主升持续跟踪第{item.days_tracked}日{actionable_tag}，{item.name}({code})，"
                        f"累计浮盈{item.cum_return_pct:+.1f}%，今日涨幅{item.last_seen_pct:+.1f}%，"
                        f"所属{sec_name}板块强度{fs:.0f}，信号梯度{grad_cn}，{item.profit_state}"
                    )
                    sc_val = 91.0 if item.gradient >= 4 else 87.0
                    candidates.append((
                        1 if item.gradient >= 4 else 2, -item.gradient, sealed_flag, -sc_val, -fs,
                        {
                            "kind": "MULTIDAY_CONTINUE",
                            "code": code,
                            "name": item.name,
                            "reason": reason,
                            "score": sc_val,
                            "source": "多日捕手",
                            "win_rate": f"跟踪{item.days_tracked}日",
                            "is_high_priority": (item.gradient >= 4),
                            "is_ebb": False,
                            "mark_ledger": True,
                        },
                    ))
                elif trans.get("is_first_catch_today"):
                    if now_ts - last_cd < 600.0:
                        continue
                    src = "梯度热榜" if item.first_catch_source == "hot_pool" else "潮汐捕手"
                    reason = (
                        f"第一时间挖掘{actionable_tag}，{item.name}晋级{grad_cn}，所属{sec_name}板块强度{fs:.0f}，"
                        f"共振{item.resonance_badge}，现价{item.last_seen_price:.2f}元，涨幅{item.last_seen_pct:+.1f}%"
                    )
                    sc_val = 90.0 if item.gradient >= 4 else (87.0 if item.gradient >= 3 else 80.0)
                    tier_r = 1 if item.gradient >= 4 else (2 if item.gradient >= 3 else 3)
                    v3_b = eng.get_v3_linkage_badge(code) if hasattr(eng, "get_v3_linkage_badge") else {}
                    if v3_b.get("short_badge"):
                        reason += f"，钟摆{v3_b['short_badge']}"
                    candidates.append((
                        tier_r, -item.gradient, sealed_flag, -sc_val, -fs,
                        {
                            "kind": "FIRST_CATCH",
                            "code": code,
                            "name": item.name,
                            "reason": reason,
                            "score": sc_val,
                            "source": src,
                            "win_rate": grad_cn,
                            "is_high_priority": (item.gradient >= 3),
                            "is_ebb": False,
                            "mark_ledger": True,
                        },
                    ))
                elif trans.get("gradient_upgraded") and item.gradient >= 3:
                    if now_ts - last_cd < 600.0:
                        continue
                    reason = (
                        f"多维共振升级{actionable_tag}，{item.name}升至{grad_cn}，{item.resonance_badge}，"
                        f"累计浮盈{item.cum_return_pct:+.1f}%，{sec_name}板块强度{fs:.0f}，{item.profit_state}"
                    )
                    sc_val = 92.0 if item.gradient >= 4 else 88.0
                    candidates.append((
                        1 if item.gradient >= 4 else 2, -item.gradient, sealed_flag, -sc_val, -fs,
                        {
                            "kind": "GRADIENT_UPGRADE",
                            "code": code,
                            "name": item.name,
                            "reason": reason,
                            "score": sc_val,
                            "source": "潮汐捕手",
                            "win_rate": grad_cn,
                            "is_high_priority": (item.gradient >= 4),
                            "is_ebb": False,
                            "mark_ledger": True,
                        },
                    ))

            # 2.4 板块/群体退潮统一经 SignalConvergenceHub 聚合压缩（单批最多 1 条摘要 + 180s 全局节流）
            if raw_macro_ebb_events:
                try:
                    from ats.signal_convergence_hub import SignalConvergenceHub
                    hub = SignalConvergenceHub.get_instance()
                    if is_force or not self.enable_convergence_hub:
                        for m_evt in raw_macro_ebb_events:
                            m_kind = str(m_evt.get("kind") or "SECTOR_EBB")
                            m_sec = str(m_evt.get("new_sector") or m_evt.get("sector") or "主线关注")
                            m_code = str(m_evt.get("lead_code") or m_evt.get("code") or "000001").zfill(6)
                            if m_kind == "GROUP_EBB_WARN":
                                m_name = f"群体退潮·{m_sec}"
                                m_cnt = int(m_evt.get("count") or 2)
                                m_names = str(m_evt.get("names_cn") or m_evt.get("name") or "")
                                m_vb = float(m_evt.get("avg_vwap_bias") or 0.0)
                                m_rsn = f"主线群体退潮警报，{m_sec}等{m_cnt}只关注强股同步破均转弱，包括{m_names}，平均距均{m_vb:+.1f}%，注意高位锁盈防守"
                                m_wr = "群体退潮"
                            else:
                                m_name = f"主线退潮·{m_sec}"
                                m_msg = str(m_evt.get("message") or "").strip()
                                m_rsn = m_msg if "主线退潮警报" in m_msg else f"【主线退潮】{m_sec} | {m_msg} | 仅供人工观察"
                                m_wr = "主线退潮"
                            rec_m = self._dispatch(
                                code=m_code,
                                name=m_name,
                                reason=m_rsn,
                                score=95.0,
                                source="潮汐退潮预警",
                                win_rate=m_wr,
                                parent=parent,
                                now_ts=now_ts,
                                is_high_priority=True,
                                is_force=True,
                            )
                            if rec_m is not None:
                                rec_m["kind"] = m_kind
                                self._last_any_dispatch_ts = now_ts
                                self._bump_channel(m_kind)
                                sent.append(rec_m)
                    else:
                        summary_evt = hub.aggregate_macro_ebb(raw_macro_ebb_events, now_ts=now_ts, is_force=False)
                        if summary_evt is not None:
                            rec_m = self._dispatch(
                                code=summary_evt["code"],
                                name=summary_evt["name"],
                                reason=summary_evt["reason"],
                                score=float(summary_evt.get("score") or 95.0),
                                source="潮汐退潮预警",
                                win_rate=str(summary_evt.get("win_rate") or "批量退潮"),
                                parent=parent,
                                now_ts=now_ts,
                                is_high_priority=True,
                                is_force=False,
                            )
                            if rec_m is not None:
                                rec_m["kind"] = str(summary_evt.get("kind") or "MACRO_EBB_SUMMARY")
                                self._last_any_dispatch_ts = now_ts
                                self._bump_channel(rec_m["kind"])
                                sent.append(rec_m)
                        else:
                            self._bump_suppressed("MACRO_EBB_AGGREGATED")
                except Exception:
                    log.debug("[CatcherBroadcaster] aggregate_macro_ebb failed", exc_info=True)

            # 2.5 合并尚未过期 (TTL=180s) 的延迟高价值买点候选
            cur_cand_keys = {(p["code"], p["kind"]) for *_r, p in candidates}
            for p_key in list(self._pending_buy_candidates.keys()):
                stashed_ts, stashed_entry = self._pending_buy_candidates[p_key]
                if (now_ts - stashed_ts) > 180.0:
                    self._pending_buy_candidates.pop(p_key, None)
                    continue
                if p_key in cur_cand_keys:
                    continue
                p_code, p_kind = p_key
                p_item = eng.ledger.get(p_code)
                if (
                    p_item is None
                    or not p_item.strong_keep
                    or int(p_item.gradient or 0) < 3
                    or int(p_item.ebb_level or 0) >= 2
                ):
                    self._pending_buy_candidates.pop(p_key, None)
                    continue
                p_bc_ts = float(getattr(p_item, "last_broadcast_ts", 0.0) or 0.0)
                p_same_day_bc = p_bc_ts if (p_bc_ts > 0 and today_str(p_bc_ts) == day) else 0.0
                p_last_cd = max(self._last_stock_cd.get(p_code, 0.0), p_same_day_bc)
                if (now_ts - p_last_cd) < 600.0:
                    self._pending_buy_candidates.pop(p_key, None)
                    continue
                p_tier = int(stashed_entry["tier_r"])
                p_sealed = 1 if self._is_sealed_limit_up(p_code, float(p_item.last_seen_pct or 0.0)) else 0
                p_fs = float(p_item.sector_follow_strength or 0.0)
                candidates.append((
                    p_tier, -int(p_item.gradient or 0), p_sealed,
                    -float(stashed_entry["payload"]["score"]), -p_fs,
                    stashed_entry["payload"],
                ))

            # 2.5 V3 钟摆时间异动动能信号（K1率先冒头 / K2引领冲关 / K4突发异动）纳入统一优先级队列
            for k_evt in (v3_kinetic_events or ()):
                if is_post_close:
                    continue
                k_code = str(k_evt.get("code") or "").zfill(6)
                k_kind = str(k_evt.get("kind") or "")
                if not k_code or k_kind not in ("V3_K1_HEAD_UP", "V3_K2_CHARGE", "V3_K4_IMPULSE"):
                    continue
                last_kcd = self._last_v3_kinetic_cd.get((k_code, k_kind), 0.0)
                if (now_ts - last_kcd) < 900.0 and not is_force:
                    self._bump_suppressed(k_kind)
                    continue
                k_name = str(k_evt.get("name") or k_code)
                c_sec = str(k_evt.get("compact_sector") or "主线板块")
                c_fs = float(k_evt.get("compact_fs") or 0.0)
                rdp = float(k_evt.get("rank_dp_pct") or 0.0)
                rvb = float(k_evt.get("rank_vb_pct") or 0.0)
                wc = float(k_evt.get("water_conc") or 0.0)
                trig = float(k_evt.get("trigger_break_px") or 0.0)
                stp = float(k_evt.get("stop_px") or 0.0)
                head_cn = (
                    "钟摆引领冲关" if k_kind == "V3_K2_CHARGE"
                    else ("钟摆突发异动" if k_kind == "V3_K4_IMPULSE" else "钟摆率先冒头")
                )
                lv_txt = f"，预埋突破{trig:.2f}元止损{stp:.2f}元" if (trig > 0 and stp > 0) else ""
                reason = (
                    f"{head_cn}，{k_name}({k_code})，所属紧凑题材{c_sec}强度{c_fs:.0f}，"
                    f"涨排前{max(1.0, 100.0 - rdp):.0f}%均排前{max(1.0, 100.0 - rvb):.0f}%，"
                    f"聚水{wc:.1f}倍{lv_txt} | 仅供人工观察"
                )
                sc_val = 91.0 if k_kind == "V3_K2_CHARGE" else (89.0 if k_kind == "V3_K4_IMPULSE" else 86.0)
                tier_r = 1 if k_kind == "V3_K2_CHARGE" else 2
                candidates.append((
                    tier_r, -3 if tier_r == 1 else -2, 0, -sc_val, -c_fs,
                    {
                        "kind": k_kind,
                        "code": k_code,
                        "name": k_name,
                        "reason": reason,
                        "score": sc_val,
                        "source": "潮汐钟摆V3",
                        "win_rate": head_cn,
                        "is_high_priority": (tier_r == 1),
                        "is_ebb": False,
                        "vwap_bias": float(k_evt.get("vwap_bias") or 0.0),
                        "price": float(k_evt.get("price") or 0.0),
                        "day_pct": float(k_evt.get("day_pct") or 0.0),
                        "vol_ratio": float(k_evt.get("vol_ratio") or k_evt.get("water_conc") or 0.0),
                        "sector": c_sec,
                        "mark_ledger": False,
                    },
                ))

            # 2.6 超跌反攻 & 次日不及预期双级出局独立通道，与 V3 钟摆彻底区隔
            _EX_KINDS = (
                "EXHAUSTION_LAUNCH",
                "EXHAUSTION_3V_BREAK",
                "EXHAUSTION_PRESSURE_WARN",
                "NEXT_DAY_WEAK_OPEN",
                "NEXT_DAY_BREAK_EXIT",
            )
            for ex_evt in (exhaustion_sprint_events or ()):
                if is_post_close:
                    continue
                ex_code = str(ex_evt.get("code") or "").zfill(6)
                ex_kind = str(ex_evt.get("kind") or "")
                if not ex_code or ex_kind not in _EX_KINDS:
                    continue
                ex_name = str(ex_evt.get("name") or ex_code)
                ex_sec = str(ex_evt.get("sector") or "独立")
                ex_source = str(ex_evt.get("source") or "潮汐超跌反攻").strip() or "潮汐超跌反攻"
                broken_cn = str(ex_evt.get("broken_cn") or "日V")
                vr_v = float(ex_evt.get("vol_ratio") or 1.0)
                v3_v = float(ex_evt.get("vwap_3d") or 0.0)
                p_lbl = str(ex_evt.get("pressure_label") or "3V")
                p_px = float(ex_evt.get("pressure_px") or 0.0)
                p_gap = float(ex_evt.get("pressure_gap_pct") or 0.0)
                stop_px = float(ex_evt.get("stop_px") or 0.0)
                obs_fu = str(ex_evt.get("observe_followup") or "").strip()
                obs_pref = str(ex_evt.get("observe_prefix") or "").strip()
                if not obs_fu and ex_source == "TDX自选监控" and not is_force:
                    try:
                        from ats.alert_notifier import AlertAckManager
                        is_risk_ex = ex_kind in ("NEXT_DAY_BREAK_EXIT", "NEXT_DAY_WEAK_OPEN", "EXHAUSTION_PRESSURE_WARN")
                        ack_sup, _ack_code, _ack_prefix = AlertAckManager.get_instance().should_suppress(
                            ex_code,
                            kind=ex_kind,
                            price=float(ex_evt.get("price") or 0.0),
                            day_pct=float(ex_evt.get("day_pct") or 0.0),
                            is_risk=is_risk_ex,
                            now_ts=now_ts,
                        )
                        if ack_sup:
                            self._bump_suppressed("USER_ACK")
                            continue
                        if _ack_code in ("OBSERVE_ESCALATED", "OBSERVE_EXPIRED"):
                            obs_fu = _ack_code
                            obs_pref = _ack_prefix
                    except Exception:
                        pass
                is_obs_followup = obs_fu in ("OBSERVE_ESCALATED", "OBSERVE_EXPIRED")
                last_excd = self._last_exhaustion_cd.get((ex_code, ex_kind), 0.0)
                if not is_obs_followup and (now_ts - last_excd) < 900.0 and not is_force:
                    self._bump_suppressed(ex_kind)
                    continue
                ack_prefix = obs_pref
                if ex_kind == "NEXT_DAY_BREAK_EXIT":
                    head_cn = "次日破位止损"
                    ex_rsn = str(ex_evt.get("exit_reason") or "击穿关键防守")
                    ex_px = float(ex_evt.get("price") or 0.0)
                    ex_dp = float(ex_evt.get("day_pct") or 0.0)
                    reason = (
                        f"次日不及预期破位止损，{ex_name}({ex_code})，{ex_rsn}，"
                        f"当前{ex_px:.2f}元跌幅{ex_dp:+.1f}%，坚决止损出局控回撤 | 仅供人工观察"
                    )
                    sc_val, tier_r, is_ebb_f = 96.0, 0, True
                elif ex_kind == "NEXT_DAY_WEAK_OPEN":
                    head_cn = "次日不及预期"
                    ex_op = float(ex_evt.get("day_open") or 0.0)
                    ex_pc = float(ex_evt.get("prev_close") or 0.0)
                    reason = (
                        f"次日不及预期预警，{ex_name}({ex_code})，低开{ex_op:.2f}元无力收复昨收{ex_pc:.2f}元，"
                        f"趁早盘反抽减仓出局 | 仅供人工观察"
                    )
                    sc_val, tier_r, is_ebb_f = 92.0, 1, True
                elif ex_kind == "EXHAUSTION_LAUNCH":
                    head_cn = "超跌反攻起跑"
                    reason = (
                        f"超跌反攻起跑，{ex_name}({ex_code})，{ex_sec}，突破{broken_cn}，"
                        f"距{p_lbl}压力{p_px:.2f}元还有{p_gap:.1f}%，防守{stop_px:.2f}元 | 仅供人工观察"
                    )
                    sc_val, tier_r, is_ebb_f = 88.0, 2, False
                elif ex_kind == "EXHAUSTION_3V_BREAK":
                    head_cn = "超跌放量破3V"
                    reason = (
                        f"超跌放量破3V加速，{ex_name}({ex_code})，{ex_sec}，量比{vr_v:.1f}倍站稳3日均价{v3_v:.2f}元，"
                        f"上档{p_lbl}压力{p_px:.2f}元空间{p_gap:.1f}%，止损上移{stop_px:.2f}元 | 仅供人工观察"
                    )
                    sc_val, tier_r, is_ebb_f = 92.0, 1, False
                else:
                    head_cn = f"超跌遇阻{p_lbl}"
                    reason = (
                        f"超跌反攻遇阻警示，{ex_name}({ex_code})，在{p_lbl}压力{p_px:.2f}元遇阻回落，"
                        f"严禁追高，注意止盈防守{stop_px:.2f}元 | 仅供人工观察"
                    )
                    sc_val, tier_r, is_ebb_f = 90.0, 1, True
                if ack_prefix and ack_prefix not in reason:
                    reason = f"{ack_prefix}{reason}"
                ex_is_holding = (
                    bool(ex_evt["is_holding"])
                    if "is_holding" in ex_evt
                    else (ex_kind in ("NEXT_DAY_BREAK_EXIT", "NEXT_DAY_WEAK_OPEN"))
                )
                ex_is_watched = (
                    bool(ex_evt["is_watched"])
                    if "is_watched" in ex_evt
                    else (ex_kind in ("NEXT_DAY_BREAK_EXIT", "NEXT_DAY_WEAK_OPEN", "EXHAUSTION_PRESSURE_WARN") or ex_source == "TDX自选监控")
                )
                candidates.append((
                    tier_r, -3 if tier_r <= 1 else -2, 0, -sc_val, 0.0,
                    {
                        "kind": ex_kind,
                        "code": ex_code,
                        "name": ex_name,
                        "reason": reason,
                        "score": sc_val,
                        "source": ex_source,
                        "win_rate": head_cn,
                        "is_high_priority": (tier_r <= 1),
                        "is_ebb": is_ebb_f,
                        "vwap_bias": float(ex_evt.get("vwap_bias") or 0.0),
                        "price": float(ex_evt.get("price") or 0.0),
                        "day_pct": float(ex_evt.get("day_pct") or 0.0),
                        "vol_ratio": float(ex_evt.get("vol_ratio") or 0.0),
                        "sector": ex_sec,
                        "is_holding": ex_is_holding,
                        "is_watched": ex_is_watched,
                        "observe_followup": obs_fu,
                        "mark_ledger": False,
                    },
                ))

            # 2.7 日线「📈主升结构」独立长周期趋势通道（与超短钟摆/超跌反攻彻底区隔）
            _MU_KINDS = ("MAIN_UPTREND_BASE_BREAK", "MAIN_UPTREND_PULLBACK", "MAIN_UPTREND_CHANNEL")
            for mu_evt in (main_uptrend_events or ()):
                if is_post_close:
                    continue
                mu_code = str(mu_evt.get("code") or "").zfill(6)
                mu_kind = str(mu_evt.get("kind") or "")
                if not mu_code or mu_kind not in _MU_KINDS:
                    continue
                last_mucd = self._last_main_uptrend_cd.get((mu_code, mu_kind), 0.0)
                if (now_ts - last_mucd) < 1200.0 and not is_force:
                    self._bump_suppressed(mu_kind)
                    continue
                mu_name = str(mu_evt.get("name") or mu_code)
                mu_sec = str(mu_evt.get("sector") or "主线趋势")
                mu_slp = float(mu_evt.get("ma20_slope5") or 0.0)
                mu_r2 = float(mu_evt.get("trend_r2") or 0.0)
                mu_stop = float(mu_evt.get("stop_px") or 0.0)
                mu_tp1 = float(mu_evt.get("tp1_px") or 0.0)
                if mu_kind == "MAIN_UPTREND_BASE_BREAK":
                    head_cn = "底转主升"
                    reason = (
                        f"底转主升突破，{mu_name}({mu_code})，{mu_sec}，"
                        f"底部均线粘合放量拐头，防守{mu_stop:.2f}元，目标{mu_tp1:.2f}元 | 仅供人工观察"
                    )
                    sc_val, tier_r = 90.0, 2
                elif mu_kind == "MAIN_UPTREND_PULLBACK":
                    head_cn = "主升回踩"
                    reason = (
                        f"主升回踩低吸，{mu_name}({mu_code})，{mu_sec}，"
                        f"20日线斜率{mu_slp:+.1f}%，趋势度{mu_r2:.2f}，守位{mu_stop:.2f}元 | 仅供人工观察"
                    )
                    sc_val, tier_r = 91.0, 1
                else:
                    head_cn = "通道主升"
                    reason = (
                        f"通道主升延续，{mu_name}({mu_code})，{mu_sec}，"
                        f"多头通道稳健斜率{mu_slp:+.1f}%，守位{mu_stop:.2f}元 | 仅供人工观察"
                    )
                    sc_val, tier_r = 86.0, 2
                candidates.append((
                    tier_r, -3 if tier_r <= 1 else -2, 0, -sc_val, 0.0,
                    {
                        "kind": mu_kind,
                        "code": mu_code,
                        "name": mu_name,
                        "reason": reason,
                        "score": sc_val,
                        "source": "潮汐主升结构",
                        "win_rate": head_cn,
                        "is_high_priority": (tier_r <= 1),
                        "is_ebb": False,
                        "vwap_bias": float(mu_evt.get("vwap_bias") or 0.0),
                        "price": float(mu_evt.get("price") or 0.0),
                        "day_pct": float(mu_evt.get("day_pct") or 0.0),
                        "vol_ratio": float(mu_evt.get("vol_ratio") or 0.0),
                        "sector": mu_sec,
                        "is_holding": False,
                        "is_watched": True,
                        "mark_ledger": False,
                    },
                ))

            # 3. 批内按优先级排序 + Top-K 限流 + 同类低优合并 + 跨批全局节流
            if candidates:
                candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
                non_p0_cooldown_ok = is_force or ((now_ts - self._last_non_p0_dispatch_ts) >= 15.0)
                max_batch = len(candidates) if is_force else 2
                dispatched_non_p0 = 0
                dispatched_wl_p0 = 0
                ebb_break_dispatched = 0
                evict_dispatched = 0
                early_ebb_dispatched = 0

                for tier_r, _neg_g, _sealed, _neg_sc, _neg_fs, payload in candidates:
                    kind = payload["kind"]
                    p_key = (payload["code"], kind)
                    is_buy_cand = (tier_r in (1, 2)) and (kind in ("FIRST_CATCH", "GRADIENT_UPGRADE", "MULTIDAY_CONTINUE"))
                    is_wl_urgent = (payload.get("source") == "TDX自选监控" and tier_r <= 1)
                    if not is_force:
                        last_rej_ts = self._last_reject_backoff.get(p_key, 0.0)
                        if last_rej_ts > 0 and (now_ts - last_rej_ts) < 45.0:
                            self._bump_suppressed(kind)
                            continue
                        if kind == "EBB_BREAK_WARN" and ebb_break_dispatched >= 1:
                            self._bump_suppressed(kind)
                            continue
                        if not non_p0_cooldown_ok and tier_r >= 2:
                            self._bump_suppressed(kind)
                            if is_buy_cand:
                                self._stash_pending_buy(p_key, now_ts, {"tier_r": tier_r, "payload": payload})
                            continue
                        if is_wl_urgent:
                            if dispatched_wl_p0 >= 3:
                                self._bump_suppressed(kind)
                                continue
                        elif dispatched_non_p0 >= max_batch:
                            self._bump_suppressed(kind)
                            if is_buy_cand:
                                self._stash_pending_buy(p_key, now_ts, {"tier_r": tier_r, "payload": payload})
                            continue
                        if kind == "WEAK_EVICT_WARN" and evict_dispatched >= 1:
                            self._bump_suppressed(kind)
                            continue
                        if kind == "EBB_EARLY_WARN" and early_ebb_dispatched >= 1:
                            self._bump_suppressed(kind)
                            continue
                        if kind == "EBB_EARLY_WARN" and has_break_or_group_ebb:
                            self._bump_suppressed(kind)
                            continue
                        # 接入 SignalConvergenceHub 质量与递进门禁（生产默认启用；synthetic bypass 可显式开关）
                        if self.enable_convergence_hub:
                            try:
                                from ats.signal_convergence_hub import SignalCandidate, SignalConvergenceHub
                                it_c = eng.ledger.get(payload["code"])
                                res_srcs = tuple(getattr(it_c, "sources_seen", ()) or ()) if it_c is not None else ()
                                c_dir = "RISK" if (payload["is_ebb"] or kind == "WEAK_EVICT_WARN") else "BUY"
                                p_rsn = str(payload["reason"] or "")
                                c_vb = float(payload.get("vwap_bias") or 0.0)
                                if c_vb == 0.0 and it_c is not None:
                                    c_vb = float(getattr(it_c, "last_vwap_bias", 0.0) or 0.0)
                                c_vr = float(payload.get("vol_ratio") or 0.0)
                                if c_vr <= 0.0 and it_c is not None:
                                    c_vr = float(getattr(it_c, "last_vol_ratio", 0.0) or 0.0)
                                c_px = float(payload.get("price") or 0.0)
                                if c_px <= 0.0 and it_c is not None:
                                    c_px = float(getattr(it_c, "last_seen_price", 0.0) or 0.0)
                                c_dp = float(payload.get("day_pct") or 0.0)
                                if c_dp == 0.0 and it_c is not None:
                                    c_dp = float(getattr(it_c, "last_seen_pct", 0.0) or 0.0)
                                c_sec_v = str(payload.get("sector") or "") or (str(getattr(it_c, "current_sector", "") or "") if it_c is not None else "")
                                c_hold = bool(payload.get("is_holding", False))
                                c_ol = bool(
                                    (it_c is not None and getattr(it_c, "is_open_low", False))
                                    or ("Open≈Low" in p_rsn)
                                    or ("开盘即最低" in p_rsn)
                                    or ("光脚" in p_rsn)
                                )
                                cand_obj = SignalCandidate(
                                    code=payload["code"],
                                    name=payload["name"],
                                    source=payload["source"],
                                    direction=c_dir,
                                    signal_kind=kind,
                                    reason=payload["reason"],
                                    raw_score=float(payload["score"]),
                                    price=c_px,
                                    day_pct=c_dp,
                                    vwap_bias_pct=c_vb,
                                    vol_ratio=c_vr,
                                    is_open_low=c_ol,
                                    is_sealed_limit=bool(self._is_sealed_limit_up(payload["code"], c_dp)) if c_dp > 0.0 else False,
                                    gradient=int(getattr(it_c, "gradient", 0) or 0) if it_c is not None else 0,
                                    resonance_sources=res_srcs,
                                    sector=c_sec_v,
                                    sector_strength=float(getattr(it_c, "sector_follow_strength", 0.0) or 0.0) if it_c is not None else 0.0,
                                    is_holding=c_hold,
                                    is_favorite=bool(payload.get("is_watched", False) or c_hold),
                                    route_id=f"{payload['source']}:{kind}",
                                    ts=now_ts,
                                    owner="ats",
                                    risk_level=2 if kind in ("EBB_BREAK_WARN", "NEXT_DAY_BREAK_EXIT") else (1 if payload["is_ebb"] else 0),
                                    observe_followup=str(payload.get("observe_followup") or ""),
                                )
                                dec = SignalConvergenceHub.get_instance().evaluate_and_admit(cand_obj)
                                if not dec.admit:
                                    self._last_reject_backoff[p_key] = now_ts
                                    self._bump_suppressed(kind)
                                    try:
                                        _ntf = self._get_notifier()
                                        _rec_fn = getattr(_ntf, "_record_alert_event", None) if _ntf is not None else None
                                        if callable(_rec_fn):
                                            _rec_fn(
                                                {
                                                    "code": payload["code"],
                                                    "name": payload["name"],
                                                    "reason": payload["reason"],
                                                    "score": float(payload["score"]),
                                                    "source": payload["source"],
                                                    "ts": now_ts,
                                                    "price": float(getattr(it_c, "last_seen_price", 0.0) or 0.0) if it_c is not None else 0.0,
                                                    "day_pct": float(getattr(it_c, "last_seen_pct", 0.0) or 0.0) if it_c is not None else 0.0,
                                                },
                                                dec.decision_code or "HOLD_IN_POOL",
                                            )
                                    except Exception:
                                        pass
                                    continue
                                if dec.merged_reason:
                                    payload = dict(payload)
                                    payload["reason"] = dec.merged_reason
                            except Exception:
                                log.debug("[CatcherBroadcaster] convergence gate skipped", exc_info=True)

                    _it_tel = eng.ledger.get(payload["code"])
                    _tel_dict = (
                        {
                            "price": float(payload.get("price") or getattr(_it_tel, "last_seen_price", 0.0) or 0.0),
                            "day_pct": float(payload.get("day_pct") or getattr(_it_tel, "last_seen_pct", 0.0) or 0.0),
                            "vb": float(payload.get("vwap_bias", 0.0) or 0.0),
                            "g": int(getattr(_it_tel, "gradient", 0) or 0),
                            "sec": str(payload.get("sector") or getattr(_it_tel, "current_sector", "") or ""),
                            "alert_kind": kind,
                            "observe_followup": str(payload.get("observe_followup") or ""),
                        }
                        if _it_tel is not None
                        else {
                            "price": float(payload.get("price") or 0.0),
                            "day_pct": float(payload.get("day_pct") or 0.0),
                            "vb": float(payload.get("vwap_bias", 0.0) or 0.0),
                            "sec": str(payload.get("sector") or ""),
                            "alert_kind": kind,
                            "observe_followup": str(payload.get("observe_followup") or ""),
                        }
                    )
                    rec = self._dispatch(
                        code=payload["code"],
                        name=payload["name"],
                        reason=payload["reason"],
                        score=payload["score"],
                        source=payload["source"],
                        win_rate=payload["win_rate"],
                        parent=parent,
                        now_ts=now_ts,
                        is_high_priority=payload["is_high_priority"],
                        is_force=is_force,
                        telemetry=_tel_dict,
                        pre_converged=(not is_force and bool(self.enable_convergence_hub)),
                    )
                    if rec is not None:
                        rec["kind"] = kind
                        if kind in ("V3_K1_HEAD_UP", "V3_K2_CHARGE", "V3_K4_IMPULSE"):
                            self._last_v3_kinetic_cd[(payload["code"], kind)] = now_ts
                        if kind in ("EXHAUSTION_LAUNCH", "EXHAUSTION_3V_BREAK", "EXHAUSTION_PRESSURE_WARN", "NEXT_DAY_WEAK_OPEN", "NEXT_DAY_BREAK_EXIT"):
                            self._last_exhaustion_cd[(payload["code"], kind)] = now_ts
                        if kind in ("MAIN_UPTREND_BASE_BREAK", "MAIN_UPTREND_PULLBACK", "MAIN_UPTREND_CHANNEL"):
                            self._last_main_uptrend_cd[(payload["code"], kind)] = now_ts
                        code_d = payload["code"]
                        self._pending_buy_candidates.pop(p_key, None)
                        self._last_reject_backoff.pop(p_key, None)
                        if payload["is_ebb"]:
                            self._last_ebb_cd[(code_d, kind)] = now_ts
                        self._last_stock_cd[code_d] = now_ts
                        self._last_any_dispatch_ts = now_ts
                        # 仅当核心买点/升级 (tier_r in (1, 2)) 下发时刷新跨批节流锚点，避免 EBB_BREAK_WARN 锁死 3s 后的买点
                        if tier_r in (1, 2):
                            self._last_non_p0_dispatch_ts = now_ts
                        if payload["mark_ledger"]:
                            eng.ledger.mark_broadcast(code_d, kind, now_ts)
                        self._bump_channel(kind)
                        sent.append(rec)
                        if is_wl_urgent:
                            dispatched_wl_p0 += 1
                        else:
                            dispatched_non_p0 += 1
                        if kind == "EBB_BREAK_WARN":
                            ebb_break_dispatched += 1
                        elif kind == "WEAK_EVICT_WARN":
                            evict_dispatched += 1
                        elif kind == "EBB_EARLY_WARN":
                            early_ebb_dispatched += 1
                    else:
                        if not is_force and self.enable_convergence_hub:
                            self._last_reject_backoff[p_key] = now_ts
                        if is_buy_cand and not is_force:
                            self._stash_pending_buy(p_key, now_ts, {"tier_r": tier_r, "payload": payload})
        return sent

    def tick_hot_rank_broadcast(
        self,
        engine: Optional[CatcherAlignmentEngine] = None,
        *,
        now: Optional[float] = None,
        parent: Any = None,
        global_interval_sec: float = 180.0,
        stock_cooldown_sec: float = 1800.0,
        is_force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """每日强度热榜与捕手留强池环形持续播报：仅在队列空闲且无近期高优信号时低频跟进。"""
        now_ts = float(now if now is not None else time.time())
        if not self.bypass_session_check and not in_trading_session(now_ts):
            return None
        day = today_str(now_ts)
        eng = engine or CatcherAlignmentEngine.get_instance()

        with self._lock:
            self._reset_if_new_day(day)
            if (now_ts - self._last_rotation_global_ts) < global_interval_sec:
                return None
            if not is_force and (now_ts - self._last_any_dispatch_ts) < 60.0:
                return None
            notifier = self._get_notifier()
            if notifier is not None and not is_force:
                q_len = len(getattr(notifier, "_notify_queue", ()) or ())
                if q_len >= 1 or bool(getattr(notifier, "_is_busy", False)):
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
            picked_step_level = 0
            for step in range(n):
                idx = (self._rotation_cursor + step) % n
                cand = pool[idx]
                code = str(cand["code"]).zfill(6)
                cand_bc_ts = float(cand.get("last_broadcast_ts", 0.0) or 0.0)
                same_day_bc = cand_bc_ts if (cand_bc_ts > 0 and today_str(cand_bc_ts) == day) else 0.0
                last_cd = max(self._last_stock_cd.get(code, 0.0), same_day_bc)
                # 若多日股突破 3/6/9% 整数台阶可缩短半数冷却
                step_level = int(max(0.0, float(cand.get("last_seen_pct", 0.0))) // 3)
                prev_step = self._last_multiday_step.get(code, 0)
                eff_cd = stock_cooldown_sec * 0.45 if step_level > prev_step and step_level >= 1 else stock_cooldown_sec
                if (now_ts - last_cd) >= eff_cd:
                    picked = cand
                    picked_idx = idx
                    picked_step_level = step_level
                    break
            if picked is None:
                return None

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

            if not is_force and self.enable_convergence_hub:
                try:
                    from ats.signal_convergence_hub import SignalCandidate, SignalConvergenceHub
                    cand_rot = SignalCandidate(
                        code=code,
                        name=name,
                        source=src,
                        direction="BUY",
                        signal_kind="HOT_RANK_ROTATION",
                        reason=reason,
                        raw_score=86.0 if int(picked.get("gradient", 0)) >= 4 else 82.0,
                        price=float(picked.get("last_seen_price", 0.0) or 0.0),
                        day_pct=day_pct,
                        is_sealed_limit=bool(self._is_sealed_limit_up(code, day_pct)),
                        gradient=int(picked.get("gradient", 0) or 0),
                        sector=sec,
                        sector_strength=fs,
                        route_id="HOT_RANK_ROTATION",
                        ts=now_ts,
                        owner="ats",
                    )
                    dec_rot = SignalConvergenceHub.get_instance().evaluate_and_admit(cand_rot)
                    if not dec_rot.admit:
                        self._bump_suppressed("HOT_RANK_ROTATION")
                        return None
                    if dec_rot.merged_reason:
                        reason = dec_rot.merged_reason
                except Exception:
                    log.debug("[CatcherBroadcaster] hot_rank convergence gate skipped", exc_info=True)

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
                telemetry={
                    "price": float(picked.get("last_seen_price", 0.0) or 0.0),
                    "day_pct": day_pct,
                    "g": int(picked.get("gradient", 0) or 0),
                    "sec": sec,
                },
                pre_converged=(not is_force and bool(self.enable_convergence_hub)),
            )
            if rec is not None:
                rec["kind"] = "HOT_RANK_ROTATION"
                self._rotation_cursor = (picked_idx + 1) % n
                self._last_multiday_step[code] = picked_step_level
                self._last_stock_cd[code] = now_ts
                self._last_rotation_global_ts = now_ts
                self._last_any_dispatch_ts = now_ts
                eng.ledger.mark_broadcast(code, "HOT_RANK_ROTATION", now_ts)
                self._bump_channel("HOT_RANK_ROTATION")
            return rec

    def get_telemetry(self) -> Dict[str, Any]:
        """返回各播报通道触发次数、抑制次数、冷却状态数量与通知队列深度。"""
        with self._lock:
            try:
                notifier = self._get_notifier()
            except Exception:
                notifier = None
            q_len = len(getattr(notifier, "_notify_queue", ()) or ()) if notifier is not None else 0
            return {
                "day": self._day,
                "channel_counts": dict(self._channel_counts),
                "suppressed_counts": dict(self._suppressed_counts),
                "total_broadcasts": int(sum(self._channel_counts.values())),
                "stock_cooldown_keys": len(self._last_stock_cd),
                "ebb_cooldown_keys": len(self._last_ebb_cd),
                "exhaustion_cooldown_keys": len(self._last_exhaustion_cd),
                "exhaustion_sprint_count": int(
                    self._channel_counts.get("EXHAUSTION_LAUNCH", 0)
                    + self._channel_counts.get("EXHAUSTION_3V_BREAK", 0)
                    + self._channel_counts.get("EXHAUSTION_PRESSURE_WARN", 0)
                    + self._channel_counts.get("NEXT_DAY_WEAK_OPEN", 0)
                    + self._channel_counts.get("NEXT_DAY_BREAK_EXIT", 0)
                ),
                "pending_buy_candidates": len(self._pending_buy_candidates),
                "notifier_queue_len": int(q_len),
            }
