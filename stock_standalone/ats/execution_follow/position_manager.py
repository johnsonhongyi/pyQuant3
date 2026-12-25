# -*- coding: utf-8 -*-
"""
ats/execution_follow/position_manager.py
----------------------------------------
持仓仓位迭代状态机、TDX 交割单只读导入、反情绪复鸣纪律器与执行审计日志。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ats.execution_follow.contracts import (
    ACT_EXIT_ALL,
    ACT_REDUCE_33,
    ACT_REDUCE_50,
    PHASE_CLOSED,
    PHASE_EXIT_URGENT,
    PHASE_EXIT_URGENT_RESIDUAL,
    PHASE_HOLDING,
    PHASE_REDUCED_1,
    PHASE_T0_LOCKED,
    PHASE_WATCHING,
    URG_P0,
    URG_P1,
    FollowPositionState,
    StrategySignal,
    norm_code6,
    resolve_cn_stock_name,
)

logger = logging.getLogger("ats.execution_follow.position")


def _default_state_path() -> Path:
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("follow_positions_state.json", get_app_root()))
    except Exception:
        import tempfile
        return Path(tempfile.gettempdir()) / "follow_positions_state.json"


def _default_audit_log_path() -> Path:
    try:
        from sys_utils import get_app_root
        p = Path(get_app_root()) / "logs" / "follow_iteration" / "follow_execution_audit.jsonl"
    except Exception:
        import tempfile
        p = Path(tempfile.gettempdir()) / "follow_execution_audit.jsonl"
    return p


def _calc_days_held(buy_date: str, today_s: str) -> int:
    bd = str(buy_date or "").strip()[:10]
    if not bd:
        return 0
    if bd >= today_s:
        return 0
    try:
        d0 = datetime.datetime.strptime(bd, "%Y-%m-%d").date()
        d1 = datetime.datetime.strptime(today_s, "%Y-%m-%d").date()
        return max(1, (d1 - d0).days)
    except Exception:
        return 1


class FollowPositionManager:
    """线程安全的持仓迭代状态机管理器（原子 JSON 持久化 + 审计日志）。"""

    def __init__(
        self,
        *,
        state_path: Optional[str | Path] = None,
        audit_log_path: Optional[str | Path] = None,
        observer_lot_max_shares: int = 100,
    ):
        self._lock = threading.RLock()
        self._state_path = Path(state_path) if state_path else _default_state_path()
        self._audit_path = Path(audit_log_path) if audit_log_path else _default_audit_log_path()
        self._observer_max = int(observer_lot_max_shares)
        self._positions: Dict[str, FollowPositionState] = {}
        self._load_state()

    # ── 读写持久化 ────────────────────────────────────────────────────────────
    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            items = raw.get("positions", {}) if isinstance(raw, dict) else {}
            if isinstance(items, dict):
                for code, d in items.items():
                    if isinstance(d, dict):
                        pos = FollowPositionState.from_dict(d)
                        if pos.code:
                            pos.name = resolve_cn_stock_name(pos.code, pos.name)
                            self._positions[pos.code] = pos
        except Exception as exc:
            logger.warning("[FollowPositionManager] 读取状态文件失败 (%s): %s", self._state_path, exc)

    def _save_state_locked(self) -> None:
        payload = {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "positions": {c: p.to_dict() for c, p in self._positions.items()},
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(self._state_path))
        except Exception as exc:
            logger.warning("[FollowPositionManager] 原子保存状态失败 (%s): %s", self._state_path, exc)

    def _append_audit(self, record: Dict[str, Any]) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._audit_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug("[FollowPositionManager] 写入审计日志失败: %s", exc)

    # ── 查询与同步 ────────────────────────────────────────────────────────────
    def list_positions(
        self,
        *,
        include_closed: bool = False,
        include_observers: bool = True,
        today_str: Optional[str] = None,
    ) -> List[FollowPositionState]:
        today_s = today_str or datetime.datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            self._refresh_t1_locked(today_s)
            out: List[FollowPositionState] = []
            for p in self._positions.values():
                if not include_closed and p.phase == PHASE_CLOSED:
                    continue
                if not include_observers and p.is_observer_lot:
                    continue
                out.append(FollowPositionState.from_dict(p.to_dict()))
        _prio = {
            PHASE_EXIT_URGENT_RESIDUAL: 0,
            PHASE_EXIT_URGENT: 1,
            PHASE_REDUCED_1: 2,
            PHASE_HOLDING: 3,
            PHASE_T0_LOCKED: 4,
            PHASE_WATCHING: 5,
            PHASE_CLOSED: 6,
        }
        out.sort(key=lambda x: (_prio.get(x.phase, 9), x.is_observer_lot, x.code))
        return out

    def get_position(self, code: str) -> Optional[FollowPositionState]:
        c6 = norm_code6(code)
        with self._lock:
            p = self._positions.get(c6)
            return FollowPositionState.from_dict(p.to_dict()) if p else None

    def get_tracked_codes(self, *, include_observers: bool = True) -> List[str]:
        return [p.code for p in self.list_positions(include_closed=False, include_observers=include_observers)]

    def _refresh_t1_locked(self, today_s: str) -> None:
        for p in self._positions.values():
            if p.current_shares <= 0:
                if p.phase != PHASE_WATCHING:
                    p.phase = PHASE_CLOSED
                p.sellable_shares = 0
                continue
            dh = _calc_days_held(p.buy_date, today_s)
            p.days_held = dh
            if dh <= 0:
                p.sellable_shares = 0
                if p.phase in (PHASE_HOLDING, PHASE_WATCHING):
                    p.phase = PHASE_T0_LOCKED
            else:
                if p.sellable_shares <= 0:
                    p.sellable_shares = p.current_shares
                if p.phase == PHASE_T0_LOCKED:
                    p.phase = PHASE_HOLDING

    def upsert_position(
        self,
        *,
        code: str,
        name: str = "",
        cost_price: float = 0.0,
        shares: int = 0,
        buy_date: str = "",
        strategy_id: str = "vwap_multiday_structure",
        notes: str = "",
        today_str: Optional[str] = None,
    ) -> FollowPositionState:
        c6 = norm_code6(code)
        today_s = today_str or datetime.datetime.now().strftime("%Y-%m-%d")
        sh = max(0, int(shares))
        bd = str(buy_date or "").strip()[:10]
        with self._lock:
            existing = self._positions.get(c6)
            if sh <= 0:
                phase = PHASE_WATCHING
                dh = 0
                sellable = 0
            else:
                dh = _calc_days_held(bd, today_s) if bd else 1
                sellable = 0 if dh <= 0 else sh
                phase = PHASE_T0_LOCKED if dh <= 0 else PHASE_HOLDING
                if existing and existing.phase in (PHASE_REDUCED_1, PHASE_EXIT_URGENT, PHASE_EXIT_URGENT_RESIDUAL) and dh > 0:
                    phase = existing.phase
            pos = FollowPositionState(
                code=c6,
                name=resolve_cn_stock_name(c6, name, existing.name if existing else ""),
                strategy_id=strategy_id or (existing.strategy_id if existing else "vwap_multiday_structure"),
                cost_price=round(float(cost_price or 0.0), 4),
                initial_shares=max(sh, existing.initial_shares if (existing and sh > 0) else sh),
                current_shares=sh,
                sellable_shares=sellable,
                buy_date=bd,
                days_held=dh,
                phase=phase,
                is_observer_lot=(0 < sh <= self._observer_max),
                highest_price_since_entry=max(float(cost_price or 0.0), existing.highest_price_since_entry if existing else 0.0),
                notes=notes or (existing.notes if existing else ""),
            )
            self._positions[c6] = pos
            self._save_state_locked()
            return FollowPositionState.from_dict(pos.to_dict())

    def remove_position(self, code: str) -> None:
        c6 = norm_code6(code)
        with self._lock:
            self._positions.pop(c6, None)
            self._save_state_locked()

    def import_from_tdx_file(self, file_path: str | Path, *, today_str: Optional[str] = None) -> int:
        from ats.holdings_sync_hub import parse_tdx_export_file
        recs = parse_tdx_export_file(file_path)
        return self._apply_holding_records(recs, today_str=today_str)

    def import_from_tdx_text(self, text: str, *, today_str: Optional[str] = None) -> int:
        from ats.holdings_sync_hub import parse_tdx_clipboard_text
        recs = parse_tdx_clipboard_text(text)
        return self._apply_holding_records(recs, today_str=today_str)

    def _apply_holding_records(self, recs: List[Any], *, today_str: Optional[str] = None) -> int:
        today_s = today_str or datetime.datetime.now().strftime("%Y-%m-%d")
        count = 0
        for r in recs:
            sh = int(round(float(getattr(r, "shares", 0.0) or 0.0)))
            if sh <= 0:
                continue
            self.upsert_position(
                code=getattr(r, "code", ""),
                name=getattr(r, "name", ""),
                cost_price=float(getattr(r, "cost_price", 0.0) or 0.0),
                shares=sh,
                buy_date=str(getattr(r, "buy_date", "") or ""),
                notes=str(getattr(r, "note", "") or "TDX导入"),
                today_str=today_s,
            )
            count += 1
        return count

    # ── 信号更新、拖延代价与仓位推进 ──────────────────────────────────────────
    def update_signal_state(
        self,
        code: str,
        signal: StrategySignal,
        *,
        current_price: float,
        now_ts: Optional[float] = None,
    ) -> FollowPositionState:
        """将策略最新信号同步到持仓状态机，维护最高价与未执行待办信息。"""
        c6 = norm_code6(code)
        t = now_ts if now_ts is not None else time.time()
        with self._lock:
            pos = self._positions.get(c6)
            if pos is None:
                return FollowPositionState(code=c6)
            if current_price > pos.highest_price_since_entry:
                pos.highest_price_since_entry = current_price
            if pos.cost_price > 0.0 and current_price > 0.0:
                pnl = (current_price / pos.cost_price - 1.0) * 100.0
                if pnl > pos.peak_pnl_pct:
                    pos.peak_pnl_pct = round(pnl, 2)

            if signal.is_sell_action and pos.sellable_shares > 0:
                if signal.action == ACT_EXIT_ALL:
                    if pos.phase != PHASE_EXIT_URGENT_RESIDUAL:
                        pos.phase = PHASE_EXIT_URGENT
                if pos.pending_action != signal.action or pos.pending_rule_id != signal.rule_id:
                    pos.pending_action = signal.action
                    pos.pending_rule_id = signal.rule_id
                    pos.pending_trigger_price = signal.trigger_price or current_price
                    pos.pending_trigger_ts = t
                    pos.pending_target_shares = signal.suggested_shares or pos.sellable_shares
                    pos.unexecuted_alert_count = 0
                else:
                    pos.pending_target_shares = signal.suggested_shares or pos.pending_target_shares
            elif not signal.is_sell_action and pos.phase not in (PHASE_EXIT_URGENT_RESIDUAL,):
                # 仅在非残余强清状态下清除旧待办（防 002129 反弹一下就撤销警示）
                if pos.phase != PHASE_EXIT_URGENT:
                    pos.pending_action = ""
                    pos.pending_rule_id = ""
                    pos.pending_trigger_price = 0.0
                    pos.pending_trigger_ts = 0.0
                    pos.pending_target_shares = 0
            return FollowPositionState.from_dict(pos.to_dict())

    def confirm_execution(
        self,
        code: str,
        *,
        sold_shares: int,
        exec_price: float,
        action: str = "",
        rule_id: str = "",
        now_ts: Optional[float] = None,
    ) -> FollowPositionState:
        """
        人工确认卖出成交后推进仓位状态机，并写入审计日志。
        关键纪律：若当前要求 EXIT_ALL 而实际卖出后仍有残余持仓，强制锁定 EXIT_URGENT_RESIDUAL！
        """
        c6 = norm_code6(code)
        t = now_ts if now_ts is not None else time.time()
        with self._lock:
            pos = self._positions.get(c6)
            if pos is None:
                raise KeyError(f"Position not found: {c6}")
            req_action = action or pos.pending_action
            req_rule = rule_id or pos.pending_rule_id
            trig_px = pos.pending_trigger_price or exec_price
            trig_ts = pos.pending_trigger_ts or t
            delay_sec = max(0.0, t - trig_ts)
            qty = max(0, min(int(sold_shares), pos.current_shares))
            slippage_yuan = round((exec_price - trig_px) * qty, 2) if (trig_px > 0 and exec_price > 0) else 0.0

            pos.current_shares = max(0, pos.current_shares - qty)
            pos.sellable_shares = max(0, pos.sellable_shares - qty)
            pos.is_observer_lot = (0 < pos.current_shares <= self._observer_max)

            if pos.current_shares <= 0:
                pos.phase = PHASE_CLOSED
                pos.pending_action = ""
                pos.pending_rule_id = ""
                pos.pending_trigger_price = 0.0
                pos.pending_trigger_ts = 0.0
                pos.pending_target_shares = 0
                pos.snooze_until_ts = 0.0
            elif req_action == ACT_EXIT_ALL or pos.phase in (PHASE_EXIT_URGENT, PHASE_EXIT_URGENT_RESIDUAL):
                # 只卖了一部分，留侥幸尾仓 -> 强制标红持续追清！
                pos.phase = PHASE_EXIT_URGENT_RESIDUAL
                pos.pending_action = ACT_EXIT_ALL
                pos.pending_target_shares = pos.sellable_shares
                pos.pending_trigger_price = trig_px
                pos.pending_trigger_ts = t
                pos.snooze_until_ts = 0.0
                pos.unexecuted_alert_count = 0
            elif req_action in (ACT_REDUCE_33, ACT_REDUCE_50):
                pos.phase = PHASE_REDUCED_1
                pos.pending_action = ""
                pos.pending_rule_id = ""
                pos.pending_trigger_price = 0.0
                pos.pending_trigger_ts = 0.0
                pos.pending_target_shares = 0
                pos.snooze_until_ts = 0.0

            ack_rec = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
                "code": c6,
                "name": pos.name,
                "action": req_action,
                "rule_id": req_rule,
                "sold_shares": qty,
                "remaining_shares": pos.current_shares,
                "trigger_price": round(trig_px, 3),
                "exec_price": round(exec_price, 3),
                "delay_sec": round(delay_sec, 1),
                "slippage_yuan": slippage_yuan,
                "new_phase": pos.phase,
            }
            pos.ack_history.append(ack_rec)
            if len(pos.ack_history) > 30:
                pos.ack_history = pos.ack_history[-30:]
            self._save_state_locked()

        self._append_audit(ack_rec)
        return self.get_position(c6) or pos

    def snooze(self, code: str, seconds: int = 300, *, now_ts: Optional[float] = None) -> None:
        c6 = norm_code6(code)
        t = now_ts if now_ts is not None else time.time()
        with self._lock:
            pos = self._positions.get(c6)
            if pos is not None:
                pos.snooze_until_ts = t + max(30, int(seconds))
                self._save_state_locked()

    def mark_alerted(self, code: str, *, now_ts: Optional[float] = None) -> None:
        c6 = norm_code6(code)
        t = now_ts if now_ts is not None else time.time()
        with self._lock:
            pos = self._positions.get(c6)
            if pos is not None:
                pos.last_alert_ts = t
                pos.unexecuted_alert_count += 1
                self._save_state_locked()

    def compute_delay_cost(
        self, pos: FollowPositionState, current_price: float, *, now_ts: Optional[float] = None
    ) -> Tuple[float, float, float]:
        """返回 (delay_sec, cost_yuan, cost_pct)。负数表示拖延后比触发价更亏。"""
        if not pos.pending_action or pos.pending_trigger_price <= 0.0 or current_price <= 0.0:
            return 0.0, 0.0, 0.0
        t = now_ts if now_ts is not None else time.time()
        delay_sec = max(0.0, t - (pos.pending_trigger_ts or t))
        shares = max(0, pos.pending_target_shares or pos.sellable_shares)
        cost_yuan = (current_price - pos.pending_trigger_price) * shares
        cost_pct = (current_price / pos.pending_trigger_price - 1.0) * 100.0
        return delay_sec, round(cost_yuan, 1), round(cost_pct, 2)


class DisciplineEscalator:
    """反情绪复鸣控制器：P0 清仓信号未执行时按周期复鸣语音/弹窗。"""

    def __init__(self, repeat_interval_sec: int = 90):
        self.repeat_interval_sec = max(30, int(repeat_interval_sec))

    def should_alert(
        self,
        pos: FollowPositionState,
        signal: StrategySignal,
        *,
        now_ts: Optional[float] = None,
    ) -> bool:
        if not signal.is_sell_action or pos.sellable_shares <= 0:
            return False
        # 小仓观察组默认不打扰主力重仓警报（除非是残余未清尾仓）
        if pos.is_observer_lot and pos.phase != PHASE_EXIT_URGENT_RESIDUAL:
            return False
        t = now_ts if now_ts is not None else time.time()
        if pos.snooze_until_ts > t:
            return False
        if pos.last_alert_ts <= 0.0:
            return True
        interval = self.repeat_interval_sec if signal.urgency == URG_P0 else max(self.repeat_interval_sec * 2, 180)
        return (t - pos.last_alert_ts) >= interval
