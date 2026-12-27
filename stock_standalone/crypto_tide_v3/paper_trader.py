# -*- coding: utf-8 -*-
"""
crypto_tide_v3/paper_trader.py
------------------------------
100% 本地纯模拟撮合交易机与快速多变体 V3 历史消融回放器。

严禁接入任何真实交易所下单 API。

核心风控与退出优先级（严格因果）：
1. `S3_HARD_STOP`：现价触及硬止损（`-3.5%` 或结构 `stop_px`），最高优先级无条件清仓，护盾绝不放宽；
2. `S1_TP1_HALF`：未减仓且达 `tp1_px` 或 `+tp1_pct%`，自动减半 50%，并将止损上移至保本 `+0.3%`；
3. 护盾检查：复用 `is_strong_uptrend_pullback_shield` 与 `should_apply_horse_race_shield`；
4. `S1_TRAIL_TP`：曾浮盈 >= 3.0% 且从峰值回撤 >= 1.8% 破 VWAP（护盾关闭时触发）；
5. `S2_BREAK`：持仓 >= `min_hold_minutes` 且护盾关闭，破 `VW+3V` 且 `OBV<MAOBV` 或 `regime==BREAKDOWN` / `K_FAIL`；
6. `S2_TIME_STOP`：持仓超 `time_stop_hours` 且浮盈 < +0.5% 清仓。
"""

from __future__ import annotations

import collections
import datetime
import math
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ats.execution_follow.pendulum_escape import is_strong_uptrend_pullback_shield
from ats.fusion.pendulum_pool import REGIME_BREAKDOWN
from ats.fusion.tide_kinetic_sequence import K_FAIL, should_apply_horse_race_shield
from ats.fusion.tide_water_and_race import (
    TIDE_WAVE_DRY_EBB_TAIL,
    TIDE_WAVE_DRY_FLOOD,
    TIDE_WAVE_PANIC_EBB,
)
from crypto_tide_v3.config import (
    CryptoEngineConfig,
    STRATEGY_VARIANTS,
    format_crypto_price,
    format_local_dt,
    get_crypto_name,
)
from crypto_tide_v3.storage import CryptoDataStore, ts_to_utc_day
from crypto_tide_v3.v3_engine import CryptoSymbolSignalState, CryptoTideV3Engine, CryptoV3FrameResult


def _fmt_ts(ts_sec: int) -> str:
    return format_local_dt(ts_sec, "%Y-%m-%d %H:%M")


def _fmt_ts_utc(ts_sec: int) -> str:
    return datetime.datetime.fromtimestamp(int(ts_sec), tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")


@dataclass
class CryptoPaperPosition:
    symbol: str
    name: str
    qty: float
    entry_price: float
    entry_ts: int
    entry_variant: str
    entry_pattern: str
    entry_wave: str
    entry_sector: str
    entry_score: float
    stop_price: float
    tp1_price: float
    peak_price: float
    last_price: float
    reduced_half: bool = False
    shield_active: bool = False
    below_break_run: int = 0
    entry_fee: float = 0.0
    realized_pnl_part: float = 0.0
    position_id: str = ""
    strategy_version: str = ""
    entry_features: Dict[str, Any] = field(default_factory=dict)
    mfe_pct: float = 0.0
    mfe_ts: int = 0
    mae_pct: float = 0.0
    mae_ts: int = 0
    shield_bars: int = 0

    @property
    def market_value(self) -> float:
        return self.qty * self.last_price

    @property
    def cost_basis(self) -> float:
        return self.qty * self.entry_price

    @property
    def unrealized_pnl_pct(self) -> float:
        if self.entry_price <= 0.0:
            return 0.0
        return (self.last_price / self.entry_price - 1.0) * 100.0

    @property
    def unrealized_pnl_usd(self) -> float:
        return (self.last_price - self.entry_price) * self.qty

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["unrealized_pnl_pct"] = round(self.unrealized_pnl_pct, 2)
        d["unrealized_pnl_usd"] = round(self.unrealized_pnl_usd, 2)
        d["market_value"] = round(self.market_value, 2)
        return d

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "CryptoPaperPosition":
        known = {k: raw[k] for k in cls.__dataclass_fields__.keys() if k in raw}
        return cls(**known)


@dataclass
class CryptoPaperTrade:
    trade_id: int
    symbol: str
    name: str
    side: str               # BUY | SELL
    rule_id: str
    qty: float
    price: float
    notional: float
    fee: float
    ts_sec: int
    entry_price: float = 0.0
    pnl_usd: float = 0.0
    pnl_pct: float = 0.0
    variant: str = ""
    pattern: str = ""
    wave_phase: str = ""
    sector: str = ""
    hold_minutes: float = 0.0
    reason: str = ""
    event_type: str = "TRADE"
    position_id: str = ""
    strategy_version: str = ""
    threshold_profile: Dict[str, Any] = field(default_factory=dict)
    entry_features: Dict[str, Any] = field(default_factory=dict)
    exit_features: Dict[str, Any] = field(default_factory=dict)
    mfe_pct: float = 0.0
    mae_pct: float = 0.0
    shield_bars: int = 0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["time_str"] = _fmt_ts(self.ts_sec)
        d["time_utc"] = _fmt_ts_utc(self.ts_sec)
        return d

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "CryptoPaperTrade":
        known = {k: raw[k] for k in cls.__dataclass_fields__.keys() if k in raw}
        return cls(**known)


class CryptoPaperTrader:
    """线程安全的纯模拟撮合交易机（支持持久化恢复与 V3 诊断拆解）。"""

    def __init__(self, config: Optional[CryptoEngineConfig] = None) -> None:
        self._lock = threading.RLock()
        self.cfg = (config or CryptoEngineConfig()).normalized()
        self.cash: float = float(self.cfg.initial_capital)
        self.initial_capital: float = float(self.cfg.initial_capital)
        self.peak_equity: float = float(self.cfg.initial_capital)
        self.max_drawdown_pct: float = 0.0
        self.total_fees: float = 0.0
        self.next_trade_id: int = 1
        self.positions: Dict[str, CryptoPaperPosition] = {}
        self.trades: List[CryptoPaperTrade] = []
        self.equity_curve: List[Dict[str, Any]] = []
        self.cooldown_until: Dict[str, int] = {}
        self.daily_buys_by_day: Dict[str, int] = {}
        self._near_miss_last_ts: Dict[str, int] = {}
        self._last_equity_ts: int = 0

    def update_config(self, cfg: CryptoEngineConfig) -> None:
        with self._lock:
            self.cfg = cfg.normalized()

    def reset_account(self, initial_capital: Optional[float] = None) -> None:
        with self._lock:
            cap = float(initial_capital if initial_capital is not None else self.cfg.initial_capital)
            self.initial_capital = max(1000.0, cap)
            self.cash = self.initial_capital
            self.peak_equity = self.initial_capital
            self.max_drawdown_pct = 0.0
            self.total_fees = 0.0
            self.next_trade_id = 1
            self.positions.clear()
            self.trades.clear()
            self.equity_curve.clear()
            self.cooldown_until.clear()
            self.daily_buys_by_day.clear()
            self._near_miss_last_ts.clear()
            self._last_equity_ts = 0

    @property
    def equity(self) -> float:
        with self._lock:
            pos_val = sum(p.market_value for p in self.positions.values())
            return self.cash + pos_val

    def _update_equity_metrics(self, ts_sec: int, *, force_append: bool = False) -> None:
        eq = self.cash + sum(p.market_value for p in self.positions.values())
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity > 0.0:
            dd = (eq / self.peak_equity - 1.0) * 100.0
            if dd < self.max_drawdown_pct:
                self.max_drawdown_pct = dd
        if force_append or (ts_sec - self._last_equity_ts >= 300):
            self._last_equity_ts = ts_sec
            self.equity_curve.append({
                "ts_sec": int(ts_sec),
                "equity": round(eq, 2),
                "cash": round(self.cash, 2),
                "pos_count": len(self.positions),
            })
            if len(self.equity_curve) > 2000:
                self.equity_curve = self.equity_curve[-2000:]

    def _matches_variant(self, st: CryptoSymbolSignalState, variant: str) -> Tuple[bool, str]:
        v = str(variant or "HYBRID_ALL").upper()
        tr = st.triggered_variants
        if v == "HYBRID_ALL":
            if not tr:
                return False, ""
            # 优先展示最具体原型
            for pref in ("V10_PREPLACED_TRUE_BREAK", "V9_ECOLOGY_HANDOFF", "V8_WATER_COUNTER_EBB", "V7_RACE_KINETIC", "ESCAPE_E1_E2_E3"):
                if pref in tr:
                    pat = st.escape_type if pref == "ESCAPE_E1_E2_E3" and st.escape_type else pref
                    return True, pat
            return True, tr[0]
        if v in tr:
            pat = st.escape_type if v == "ESCAPE_E1_E2_E3" and st.escape_type else v
            return True, pat
        return False, ""

    def _threshold_profile(self) -> Dict[str, Any]:
        return {
            "variant": str(self.cfg.strategy_variant),
            "version": str(self.cfg.strategy_version),
            "daily_trade_cap": int(self.cfg.daily_trade_cap),
            "hard_stop_pct": float(self.cfg.hard_stop_pct),
            "tp1_pct": float(self.cfg.tp1_pct),
            "min_hold_minutes": int(self.cfg.min_hold_minutes),
            "cooldown_minutes": int(self.cfg.cooldown_minutes),
            "enable_race_shield": bool(self.cfg.enable_race_shield),
        }

    def _execute_buy(
        self,
        sym: str,
        price: float,
        ts_sec: int,
        *,
        variant: str,
        pattern: str,
        wave_phase: str,
        sector: str,
        score: float,
        stop_px: float,
        tp1_px: float,
        reason: str,
        entry_features: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        if price <= 0.0 or not math.isfinite(price):
            return None
        if sym in self.positions:
            return None
        if len(self.positions) >= self.cfg.max_positions:
            return None

        eq = self.cash + sum(p.market_value for p in self.positions.values())
        budget = min(self.cash, eq * self.cfg.position_size_pct)
        if budget < 10.0:
            return None

        exec_px = price * (1.0 + self.cfg.slippage_rate)
        fee_rate = self.cfg.fee_rate
        notional = budget / (1.0 + fee_rate)
        qty = notional / exec_px
        fee = notional * fee_rate
        total_cost = notional + fee
        if total_cost > self.cash + 1e-6:
            return None

        self.cash = max(0.0, self.cash - total_cost)
        self.total_fees += fee

        hard_stop_floor = exec_px * (1.0 + self.cfg.hard_stop_pct / 100.0)
        eff_stop = min(hard_stop_floor, stop_px) if (stop_px > 0.0 and stop_px < exec_px) else hard_stop_floor
        # 但不能低于 -8% 防畸变
        eff_stop = max(eff_stop, exec_px * 0.92)
        eff_tp1 = tp1_px if (tp1_px > exec_px * 1.015) else exec_px * (1.0 + self.cfg.tp1_pct / 100.0)
        pos_id = f"{sym}_{int(ts_sec)}_{self.next_trade_id}"
        e_feats = dict(entry_features or {})

        pos = CryptoPaperPosition(
            symbol=sym,
            name=get_crypto_name(sym),
            qty=qty,
            entry_price=exec_px,
            entry_ts=int(ts_sec),
            entry_variant=variant,
            entry_pattern=pattern,
            entry_wave=wave_phase,
            entry_sector=sector,
            entry_score=score,
            stop_price=eff_stop,
            tp1_price=eff_tp1,
            peak_price=exec_px,
            last_price=price,
            entry_fee=fee,
            position_id=pos_id,
            strategy_version=self.cfg.strategy_version,
            entry_features=e_feats,
            mfe_ts=int(ts_sec),
            mae_ts=int(ts_sec),
        )
        self.positions[sym] = pos
        tr = CryptoPaperTrade(
            trade_id=self.next_trade_id,
            symbol=sym,
            name=pos.name,
            side="BUY",
            rule_id=pattern or "AUTO_BUY",
            qty=qty,
            price=exec_px,
            notional=notional,
            fee=fee,
            ts_sec=int(ts_sec),
            entry_price=exec_px,
            variant=variant,
            pattern=pattern,
            wave_phase=wave_phase,
            sector=sector,
            reason=reason,
            event_type="TRADE",
            position_id=pos_id,
            strategy_version=self.cfg.strategy_version,
            threshold_profile=self._threshold_profile(),
            entry_features=e_feats,
        )
        self.next_trade_id += 1
        self.trades.append(tr)
        if len(self.trades) > 5000:
            self.trades = self.trades[-5000:]
        return tr.to_dict()

    def _execute_sell(
        self,
        sym: str,
        price: float,
        ratio: float,
        ts_sec: int,
        *,
        rule_id: str,
        reason: str,
        exit_features: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        pos = self.positions.get(sym)
        if pos is None or price <= 0.0:
            return None
        r = max(0.0, min(1.0, float(ratio)))
        if r <= 0.0:
            return None
        is_full = r >= 0.99
        sell_qty = pos.qty if is_full else (pos.qty * r)
        exec_px = price * (1.0 - self.cfg.slippage_rate)
        notional = sell_qty * exec_px
        fee = notional * self.cfg.fee_rate
        net_proceeds = max(0.0, notional - fee)

        # 按卖出比例分摊入场手续费
        alloc_entry_fee = pos.entry_fee * (sell_qty / max(pos.qty, 1e-12))
        pnl_usd = (exec_px - pos.entry_price) * sell_qty - fee - alloc_entry_fee
        cost_part = pos.entry_price * sell_qty
        pnl_pct = (pnl_usd / cost_part * 100.0) if cost_part > 0.0 else 0.0
        hold_mins = max(0.0, (int(ts_sec) - pos.entry_ts) / 60.0)

        self.cash += net_proceeds
        self.total_fees += fee

        tr = CryptoPaperTrade(
            trade_id=self.next_trade_id,
            symbol=sym,
            name=pos.name,
            side="SELL",
            rule_id=rule_id,
            qty=sell_qty,
            price=exec_px,
            notional=notional,
            fee=fee,
            ts_sec=int(ts_sec),
            entry_price=pos.entry_price,
            pnl_usd=round(pnl_usd, 4),
            pnl_pct=round(pnl_pct, 3),
            variant=pos.entry_variant,
            pattern=pos.entry_pattern,
            wave_phase=pos.entry_wave,
            sector=pos.entry_sector,
            hold_minutes=round(hold_mins, 1),
            reason=reason,
            event_type="TRADE",
            position_id=pos.position_id,
            strategy_version=pos.strategy_version or self.cfg.strategy_version,
            threshold_profile=self._threshold_profile(),
            entry_features=dict(pos.entry_features or {}),
            exit_features=dict(exit_features or {}),
            mfe_pct=round(float(pos.mfe_pct), 3),
            mae_pct=round(float(pos.mae_pct), 3),
            shield_bars=int(pos.shield_bars),
        )
        self.next_trade_id += 1
        self.trades.append(tr)
        if len(self.trades) > 5000:
            self.trades = self.trades[-5000:]

        if is_full:
            self.positions.pop(sym, None)
            cd_sec = int(self.cfg.cooldown_minutes) * 60
            if cd_sec > 0:
                self.cooldown_until[sym] = int(ts_sec) + cd_sec
        else:
            pos.qty = max(0.0, pos.qty - sell_qty)
            pos.entry_fee = max(0.0, pos.entry_fee - alloc_entry_fee)
            pos.realized_pnl_part += pnl_usd
            if rule_id == "S1_TP1_HALF":
                pos.reduced_half = True
                pos.stop_price = max(pos.stop_price, pos.entry_price * 1.003)  # 上移保本 +0.3%

        return tr.to_dict()

    def on_frame(
        self,
        frame: CryptoV3FrameResult,
        *,
        near_miss_out: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """根据最新 V3 分钟帧自动执行风控出场与信号开仓，返回本次产生的成交列表。"""
        events: List[Dict[str, Any]] = []
        ts_sec = int(frame.ts_sec)
        utc_day = str(frame.utc_day or ts_to_utc_day(ts_sec))

        def _pack_feats(st_obj: CryptoSymbolSignalState, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            d = st_obj.to_feature_snapshot()
            d["wave_phase"] = frame.wave_phase
            d["mkt_water_vr"] = round(float(frame.mkt_water_vr), 3)
            d["mkt_up_ratio"] = round(float(frame.mkt_up_ratio), 2)
            d["mkt_med_dp"] = round(float(frame.mkt_med_dp), 3)
            if extra:
                d.update(extra)
            return d

        with self._lock:
            # 1. 先检查并更新所有持仓（风控优先级严格高于开仓）
            for sym in list(self.positions.keys()):
                st = frame.symbol_states.get(sym)
                pos = self.positions.get(sym)
                if pos is None or st is None or st.price <= 0.0:
                    continue

                px = float(st.price)
                pos.last_price = px
                if px > pos.peak_price:
                    pos.peak_price = px
                hold_mins = max(0.0, (ts_sec - pos.entry_ts) / 60.0)
                pnl_pct = pos.unrealized_pnl_pct
                if pnl_pct > pos.mfe_pct:
                    pos.mfe_pct = pnl_pct
                    pos.mfe_ts = ts_sec
                if pnl_pct < pos.mae_pct:
                    pos.mae_pct = pnl_pct
                    pos.mae_ts = ts_sec
                peak_pct = ((pos.peak_price / pos.entry_price - 1.0) * 100.0) if pos.entry_price > 0.0 else 0.0
                drawdown_from_peak = ((px / pos.peak_price - 1.0) * 100.0) if pos.peak_price > 0.0 else 0.0

                # 1) 硬止损最高优先级（护盾绝不可放宽）
                if px <= pos.stop_price or pnl_pct <= self.cfg.hard_stop_pct:
                    ev = self._execute_sell(
                        sym, px, 1.0, ts_sec,
                        rule_id="S3_HARD_STOP",
                        reason=f"触及止损红线({format_crypto_price(pos.stop_price)}, 浮盈{pnl_pct:+.2f}%)",
                        exit_features=_pack_feats(st, {"shield_active": pos.shield_active}),
                    )
                    if ev:
                        events.append(ev)
                    continue

                # 2) TP1 第一批 50% 止盈 + 上移保本
                if not pos.reduced_half and (px >= pos.tp1_price or pnl_pct >= self.cfg.tp1_pct):
                    ev = self._execute_sell(
                        sym, px, 0.5, ts_sec,
                        rule_id="S1_TP1_HALF",
                        reason=f"触及TP1止盈位({format_crypto_price(pos.tp1_price)}, +{pnl_pct:.2f}%), 减半并上移保本",
                        exit_features=_pack_feats(st, {"shield_active": pos.shield_active}),
                    )
                    if ev:
                        events.append(ev)
                    continue

                # 3) 护盾计算（仅用于屏蔽普通移动止盈与弱洗盘）
                up_shield = is_strong_uptrend_pullback_shield(
                    price=px,
                    vw=st.vwap,
                    v3=st.v3,
                    prev_close=0.0,
                    vw_slope_pct=st.vw_slope_15m,
                    obv=st.obv,
                    maobv=st.maobv,
                )
                race_shield = False
                if self.cfg.enable_race_shield:
                    race_shield = bool(
                        should_apply_horse_race_shield(
                            rank_dp_pct=st.rank_dp_pct,
                            compact_fs=st.compact_fs,
                            is_new_ecology=st.ecology_handoff,
                        )
                    )
                pos.shield_active = bool(up_shield or race_shield)
                if pos.shield_active:
                    pos.shield_bars += 1

                # 4) 移动止盈（护盾关闭且曾浮盈 >= 3.0% 且从峰值回撤 >= 1.8% 破 VWAP）
                if (
                    not pos.shield_active
                    and hold_mins >= self.cfg.min_hold_minutes
                    and peak_pct >= 3.0
                    and drawdown_from_peak <= -1.8
                    and st.vwap > 0.0
                    and px < st.vwap * 0.999
                ):
                    ev = self._execute_sell(
                        sym, px, 1.0, ts_sec,
                        rule_id="S1_TRAIL_TP",
                        reason=f"峰值+{peak_pct:.2f}%回撤{drawdown_from_peak:.2f}%破VWAP(护盾关闭)",
                        exit_features=_pack_feats(st, {"shield_active": pos.shield_active}),
                    )
                    if ev:
                        events.append(ev)
                    continue

                # 5) 双线破位 / 动能失败清仓（护盾关闭且满足最小持仓）
                broken_now = (
                    (st.vwap > 0.0 and st.v3 > 0.0 and px < st.vwap * 0.998 and px < st.v3 * 0.998 and not st.obv_strong)
                    or st.regime == REGIME_BREAKDOWN
                    or st.kinetic_state == K_FAIL
                )
                if broken_now and not pos.shield_active:
                    pos.below_break_run += 1
                else:
                    pos.below_break_run = 0

                if hold_mins >= self.cfg.min_hold_minutes and pos.below_break_run >= 3:
                    ev = self._execute_sell(
                        sym, px, 1.0, ts_sec,
                        rule_id="S2_BREAK",
                        reason=f"连续{pos.below_break_run}m破位/动能失败({st.regime_label}/{st.kinetic_label})",
                        exit_features=_pack_feats(st, {"shield_active": pos.shield_active}),
                    )
                    if ev:
                        events.append(ev)
                    continue

                # 6) 时间止损
                if hold_mins >= self.cfg.time_stop_hours * 60.0 and pnl_pct < 0.5:
                    ev = self._execute_sell(
                        sym, px, 1.0, ts_sec,
                        rule_id="S2_TIME_STOP",
                        reason=f"持仓超{self.cfg.time_stop_hours:.0f}h且收益仅{pnl_pct:+.2f}%",
                        exit_features=_pack_feats(st, {"shield_active": pos.shield_active}),
                    )
                    if ev:
                        events.append(ev)
                    continue

            # 2. 按 horse_race_score 降序扫描自动开仓候选（带每日开仓上限，退潮期减半）
            eff_daily_cap = (
                max(1, int(self.cfg.daily_trade_cap) // 2)
                if frame.wave_phase in (TIDE_WAVE_PANIC_EBB, TIDE_WAVE_DRY_EBB_TAIL, TIDE_WAVE_DRY_FLOOD)
                else int(self.cfg.daily_trade_cap)
            )
            bought_today = int(self.daily_buys_by_day.get(utc_day, 0))
            bought_syms_this_frame: set[str] = set()
            if self.cfg.auto_trade_enabled and len(self.positions) < self.cfg.max_positions and bought_today < eff_daily_cap:
                candidates: List[Tuple[float, CryptoSymbolSignalState, str]] = []
                for sym, st in frame.symbol_states.items():
                    if not st.fresh or st.price <= 0.0:
                        continue
                    if sym in self.positions:
                        continue
                    if ts_sec < int(self.cooldown_until.get(sym, 0)):
                        continue
                    matched, pat = self._matches_variant(st, self.cfg.strategy_variant)
                    if matched:
                        candidates.append((st.horse_race_score, st, pat))
                candidates.sort(key=lambda x: x[0], reverse=True)

                for _score, st, pat in candidates:
                    if len(self.positions) >= self.cfg.max_positions or bought_today >= eff_daily_cap:
                        break
                    ev = self._execute_buy(
                        st.symbol,
                        st.price,
                        ts_sec,
                        variant=self.cfg.strategy_variant,
                        pattern=pat,
                        wave_phase=frame.wave_phase,
                        sector=st.compact_sector,
                        score=st.horse_race_score,
                        stop_px=st.stop_px,
                        tp1_px=st.tp1_px,
                        reason=f"{pat} | {frame.wave_label} | 赛马{st.horse_race_score:.0f}分 RankVB={st.rank_vb_pct:.0f}% | {st.compact_sector}",
                        entry_features=_pack_feats(st),
                    )
                    if ev:
                        events.append(ev)
                        bought_today += 1
                        bought_syms_this_frame.add(st.symbol)
                        self.daily_buys_by_day[utc_day] = bought_today
                        if len(self.daily_buys_by_day) > 10:
                            for old_d in sorted(self.daily_buys_by_day.keys())[:-10]:
                                self.daily_buys_by_day.pop(old_d, None)

            # 3. 轻量节流记录 NEAR_MISS 近失样本（仅当调用方传入 near_miss_out）
            if near_miss_out is not None and self.cfg.enable_near_miss_audit:
                for sym, st in frame.symbol_states.items():
                    if not st.fresh or sym in self.positions or sym in bought_syms_this_frame:
                        continue
                    if not (st.horse_race_score >= 65.0 or bool(st.escape_type)):
                        continue
                    if ts_sec - int(self._near_miss_last_ts.get(sym, 0)) < 3600:
                        continue
                    self._near_miss_last_ts[sym] = ts_sec
                    failed_gates = [str(g.get("gate", "")) for g in st.audit_gates if not g.get("ok")]
                    near_miss_out.append({
                        "event_type": "NEAR_MISS",
                        "symbol": sym,
                        "ts_sec": ts_sec,
                        "time_str": _fmt_ts(ts_sec),
                        "time_utc": _fmt_ts_utc(ts_sec),
                        "strategy_version": self.cfg.strategy_version,
                        "variant": self.cfg.strategy_variant,
                        "wave_phase": frame.wave_phase,
                        "failed_gates": failed_gates,
                        "features": _pack_feats(st),
                    })

            self._update_equity_metrics(ts_sec, force_append=bool(events))
        return events

    def manual_buy(self, symbol: str, price: float, *, ts_sec: Optional[int] = None, reason: str = "手动模拟测试买入") -> Optional[Dict[str, Any]]:
        sym = str(symbol).strip().upper()
        ts = int(ts_sec if ts_sec is not None else time.time())
        with self._lock:
            ev = self._execute_buy(
                sym, price, ts,
                variant="MANUAL", pattern="MANUAL_TEST",
                wave_phase="MANUAL", sector="", score=0.0,
                stop_px=price * (1.0 + self.cfg.hard_stop_pct / 100.0),
                tp1_px=price * (1.0 + self.cfg.tp1_pct / 100.0),
                reason=reason,
            )
            self._update_equity_metrics(ts, force_append=True)
            return ev

    def manual_reduce(self, symbol: str, ratio: float, price: float, *, ts_sec: Optional[int] = None, reason: str = "手动模拟减仓") -> Optional[Dict[str, Any]]:
        sym = str(symbol).strip().upper()
        ts = int(ts_sec if ts_sec is not None else time.time())
        with self._lock:
            ev = self._execute_sell(sym, price, ratio, ts, rule_id="MANUAL_REDUCE", reason=reason)
            self._update_equity_metrics(ts, force_append=True)
            return ev

    def manual_close(self, symbol: str, price: float, *, ts_sec: Optional[int] = None, reason: str = "手动模拟平仓") -> Optional[Dict[str, Any]]:
        sym = str(symbol).strip().upper()
        ts = int(ts_sec if ts_sec is not None else time.time())
        with self._lock:
            ev = self._execute_sell(sym, price, 1.0, ts, rule_id="MANUAL_CLOSE", reason=reason)
            self._update_equity_metrics(ts, force_append=True)
            return ev

    def compute_diagnostics(self) -> Dict[str, Any]:
        """计算账户绩效与按原型/波次/退出规则拆解的 V3 诊断报表。"""
        with self._lock:
            pos_val = sum(p.market_value for p in self.positions.values())
            eq = self.cash + pos_val
            total_ret_pct = ((eq / self.initial_capital - 1.0) * 100.0) if self.initial_capital > 0 else 0.0
            sells = [t for t in self.trades if t.side == "SELL"]
            wins = [t for t in sells if t.pnl_usd > 0.0]
            losses = [t for t in sells if t.pnl_usd <= 0.0]
            gross_win = sum(t.pnl_usd for t in wins)
            gross_loss = abs(sum(t.pnl_usd for t in losses))
            pf = (gross_win / gross_loss) if gross_loss > 1e-6 else (99.0 if gross_win > 0 else 0.0)
            win_rate = (len(wins) / len(sells) * 100.0) if sells else 0.0
            avg_pnl_pct = (sum(t.pnl_pct for t in sells) / len(sells)) if sells else 0.0

            def _group_stats(key_fn) -> List[Dict[str, Any]]:
                buckets: Dict[str, List[CryptoPaperTrade]] = {}
                for t in sells:
                    k = str(key_fn(t) or "UNKNOWN")
                    buckets.setdefault(k, []).append(t)
                rows = []
                for k, grp in buckets.items():
                    g_w = sum(1 for x in grp if x.pnl_usd > 0.0)
                    g_gw = sum(x.pnl_usd for x in grp if x.pnl_usd > 0.0)
                    g_gl = abs(sum(x.pnl_usd for x in grp if x.pnl_usd <= 0.0))
                    g_pf = (g_gw / g_gl) if g_gl > 1e-6 else (99.0 if g_gw > 0 else 0.0)
                    rows.append({
                        "key": k,
                        "count": len(grp),
                        "win_rate_pct": round(g_w / len(grp) * 100.0, 1),
                        "avg_pnl_pct": round(sum(x.pnl_pct for x in grp) / len(grp), 2),
                        "pnl_usd": round(sum(x.pnl_usd for x in grp), 2),
                        "pf": round(g_pf, 2),
                    })
                rows.sort(key=lambda x: x["count"], reverse=True)
                return rows

            return {
                "initial_capital": round(self.initial_capital, 2),
                "cash": round(self.cash, 2),
                "position_value": round(pos_val, 2),
                "equity": round(eq, 2),
                "total_return_pct": round(total_ret_pct, 2),
                "max_drawdown_pct": round(self.max_drawdown_pct, 2),
                "total_fees": round(self.total_fees, 2),
                "open_positions": len(self.positions),
                "closed_trades": len(sells),
                "total_orders": len(self.trades),
                "win_rate_pct": round(win_rate, 1),
                "avg_pnl_pct": round(avg_pnl_pct, 2),
                "profit_factor": round(pf, 2),
                "by_pattern": _group_stats(lambda t: t.pattern),
                "by_wave": _group_stats(lambda t: t.wave_phase),
                "by_exit_rule": _group_stats(lambda t: t.rule_id),
            }

    def to_state_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "initial_capital": self.initial_capital,
                "cash": self.cash,
                "peak_equity": self.peak_equity,
                "max_drawdown_pct": self.max_drawdown_pct,
                "total_fees": self.total_fees,
                "next_trade_id": self.next_trade_id,
                "positions": {k: v.to_dict() for k, v in self.positions.items()},
                "trades": [t.to_dict() for t in self.trades[-1000:]],
                "equity_curve": self.equity_curve[-1000:],
                "cooldown_until": dict(self.cooldown_until),
                "daily_buys_by_day": dict(self.daily_buys_by_day),
            }

    def load_state_dict(self, raw: Dict[str, Any]) -> None:
        if not isinstance(raw, dict) or not raw:
            return
        with self._lock:
            self.initial_capital = float(raw.get("initial_capital", self.initial_capital))
            self.cash = float(raw.get("cash", self.cash))
            self.peak_equity = float(raw.get("peak_equity", self.peak_equity))
            self.max_drawdown_pct = float(raw.get("max_drawdown_pct", 0.0))
            self.total_fees = float(raw.get("total_fees", 0.0))
            self.next_trade_id = int(raw.get("next_trade_id", 1))
            self.positions = {}
            for k, v in (raw.get("positions") or {}).items():
                if isinstance(v, dict):
                    try:
                        self.positions[k] = CryptoPaperPosition.from_dict(v)
                    except Exception:
                        continue
            self.trades = []
            for t in (raw.get("trades") or []):
                if isinstance(t, dict):
                    try:
                        self.trades.append(CryptoPaperTrade.from_dict(t))
                    except Exception:
                        continue
            self.equity_curve = list(raw.get("equity_curve") or [])
            self.cooldown_until = {str(k): int(v) for k, v in (raw.get("cooldown_until") or {}).items()}
            self.daily_buys_by_day = {str(k): int(v) for k, v in (raw.get("daily_buys_by_day") or {}).items()}


def analyze_audit_evolution(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """
    面向 V3 策略持续自动迭代的审计日志归因分析：
    - 兼容旧版仅含基础字段的 JSONL 记录；
    - 汇总赢家/输家特征均值对比、MFE/MAE、收益兑现率及 NEAR_MISS 高频拦截门控；
    - 自动输出数据驱动的阈值迭代建议。
    """
    trade_sells: List[Dict[str, Any]] = []
    near_misses: List[Dict[str, Any]] = []
    buy_total = 0
    for rec in records:
        if not isinstance(rec, dict):
            continue
        et = str(rec.get("event_type", "TRADE") or "TRADE").upper()
        if et == "NEAR_MISS":
            near_misses.append(rec)
        else:
            side = str(rec.get("side", "")).upper()
            if side == "BUY":
                buy_total += 1
            elif side == "SELL":
                trade_sells.append(rec)

    wins = [t for t in trade_sells if float(t.get("pnl_usd", 0.0) or 0.0) > 0.0]
    losses = [t for t in trade_sells if float(t.get("pnl_usd", 0.0) or 0.0) <= 0.0]
    gross_win = sum(float(t.get("pnl_usd", 0.0) or 0.0) for t in wins)
    gross_loss = abs(sum(float(t.get("pnl_usd", 0.0) or 0.0) for t in losses))
    cnt = len(trade_sells)
    pf = round(gross_win / gross_loss, 2) if gross_loss > 1e-6 else (99.0 if gross_win > 0 else 0.0)
    wr = round(len(wins) / cnt * 100.0, 1) if cnt > 0 else 0.0
    avg_pnl = round(sum(float(t.get("pnl_pct", 0.0) or 0.0) for t in trade_sells) / cnt, 2) if cnt > 0 else 0.0

    mfes = [float(t["mfe_pct"]) for t in trade_sells if "mfe_pct" in t]
    maes = [float(t["mae_pct"]) for t in trade_sells if "mae_pct" in t]
    avg_mfe = round(sum(mfes) / len(mfes), 2) if mfes else 0.0
    avg_mae = round(sum(maes) / len(maes), 2) if maes else 0.0
    capture_vals = [
        float(t.get("pnl_pct", 0.0) or 0.0) / float(t["mfe_pct"])
        for t in trade_sells
        if float(t.get("mfe_pct", 0.0) or 0.0) >= 0.5
    ]
    avg_capture = round(sum(capture_vals) / len(capture_vals), 2) if capture_vals else 0.0

    def _bucket(key_fn) -> Dict[str, Dict[str, Any]]:
        grp: Dict[str, List[Dict[str, Any]]] = {}
        for t in trade_sells:
            grp.setdefault(str(key_fn(t) or "UNKNOWN"), []).append(t)
        out: Dict[str, Dict[str, Any]] = {}
        for k, items in grp.items():
            gw = sum(1 for x in items if float(x.get("pnl_usd", 0.0) or 0.0) > 0.0)
            out[k] = {
                "count": len(items),
                "win_rate_pct": round(gw / len(items) * 100.0, 1),
                "avg_pnl_pct": round(sum(float(x.get("pnl_pct", 0.0) or 0.0) for x in items) / len(items), 2),
            }
        return out

    feat_keys = ("horse_race_score", "rank_vb_pct", "water_conc", "compact_fs", "bias20_prev_pct")
    feature_diff: Dict[str, Dict[str, float]] = {}
    for fk in feat_keys:
        w_vals = [float(t["entry_features"][fk]) for t in wins if isinstance(t.get("entry_features"), dict) and fk in t["entry_features"]]
        l_vals = [float(t["entry_features"][fk]) for t in losses if isinstance(t.get("entry_features"), dict) and fk in t["entry_features"]]
        feature_diff[fk] = {
            "win_avg": round(sum(w_vals) / len(w_vals), 2) if w_vals else 0.0,
            "loss_avg": round(sum(l_vals) / len(l_vals), 2) if l_vals else 0.0,
        }

    gate_counts: Dict[str, int] = collections.Counter()
    for nm in near_misses:
        for g in (nm.get("failed_gates") or []):
            gate_counts[str(g)] += 1
    top_near_miss_gates = [{"gate": g, "count": c} for g, c in gate_counts.most_common(5)]

    suggestions: List[str] = []
    if cnt < 10:
        suggestions.append(f"当前已平仓波段仅 {cnt} 笔（买入 {buy_total} 笔 / 近失 {len(near_misses)} 条），建议继续累积 >= 20 笔样本后再微调参数。")
    else:
        if pf < 1.0:
            suggestions.append(f"盈亏比 PF={pf:.2f} < 1.0，建议优先收紧亏损集中在低水/退潮波次的入场阈值。")
        if avg_mfe >= 2.0 and avg_capture < 0.35:
            suggestions.append(f"平均 MFE +{avg_mfe:.2f}% 但收益兑现率仅 {avg_capture:.2f}，建议下调 TP1 或收紧移动止盈回撤阈值。")
        if feature_diff["water_conc"]["win_avg"] > feature_diff["water_conc"]["loss_avg"] + 0.3:
            suggestions.append(
                f"赢家吸水均值 {feature_diff['water_conc']['win_avg']:.2f}x 显著高于输家 {feature_diff['water_conc']['loss_avg']:.2f}x，可上调吸水集中度门控。"
            )
    if top_near_miss_gates:
        suggestions.append(f"最常拦截强票的门控: {top_near_miss_gates[0]['gate']} ({top_near_miss_gates[0]['count']}次)。")

    return {
        "total_buy_orders": buy_total,
        "total_closed_waves": cnt,
        "near_miss_count": len(near_misses),
        "win_rate_pct": wr,
        "profit_factor": pf,
        "avg_pnl_pct": avg_pnl,
        "avg_mfe_pct": avg_mfe,
        "avg_mae_pct": avg_mae,
        "avg_capture_ratio": avg_capture,
        "by_version": _bucket(lambda t: t.get("strategy_version", "LEGACY")),
        "by_pattern": _bucket(lambda t: t.get("pattern", "")),
        "by_wave": _bucket(lambda t: t.get("wave_phase", "")),
        "feature_diff": feature_diff,
        "top_near_miss_gates": top_near_miss_gates,
        "suggestions": suggestions,
    }


def run_fast_v3_replay(
    store: CryptoDataStore,
    symbols: Sequence[str],
    *,
    days: int = 3,
    variants: Optional[Sequence[str]] = None,
    base_config: Optional[CryptoEngineConfig] = None,
) -> Dict[str, Any]:
    """
    使用本地已持久化 1m + 1d 数据执行严格因果快速 V3 变体消融回放。
    每个变体独立拥有一个干净的模拟账户，零污染实时账本。
    """
    t0 = time.perf_counter()
    syms = [str(s).strip().upper() for s in symbols if str(s).strip()]
    use_variants = list(variants or STRATEGY_VARIANTS)
    avail_days = store.list_available_1m_days()
    target_days = avail_days[-max(1, int(days)):] if avail_days else []
    if not target_days or not syms:
        return {
            "days": target_days,
            "frames_processed": 0,
            "elapsed_ms": 0.0,
            "results": [],
        }

    # 按 UTC 分钟收集所有 bar
    all_1d = store.get_all_1d_bars()
    by_ts: Dict[int, Dict[str, Dict[str, float]]] = {}
    for d in target_days:
        snap = store.get_day_1m_snapshot(d)
        for sym in syms:
            arr = snap.get(sym)
            if arr is None or len(arr) == 0:
                continue
            for r in arr:
                ts_i = int(r["ts_sec"])
                by_ts.setdefault(ts_i, {})[sym] = {
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r["volume"]),
                    "quote_vol": float(r["quote_vol"]),
                }

    sorted_ts = sorted(by_ts.keys())
    engine = CryptoTideV3Engine(syms)
    traders: Dict[str, CryptoPaperTrader] = {}
    b_cfg = (base_config or CryptoEngineConfig(symbols=syms)).normalized()
    for var in use_variants:
        v_cfg = CryptoEngineConfig.from_dict({**b_cfg.to_dict(), "strategy_variant": var, "auto_trade_enabled": True})
        traders[var] = CryptoPaperTrader(v_cfg)

    for ts_i in sorted_ts:
        frame = engine.step_minute(ts_i, by_ts[ts_i], daily_bars_by_sym=all_1d, is_warmup=False)
        for trader in traders.values():
            trader.on_frame(frame)

    results = []
    for var in use_variants:
        diag = traders[var].compute_diagnostics()
        diag["variant"] = var
        results.append(diag)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "days": target_days,
        "frames_processed": len(sorted_ts),
        "elapsed_ms": round(elapsed_ms, 1),
        "results": results,
    }
