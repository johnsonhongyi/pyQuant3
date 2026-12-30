# -*- coding: utf-8 -*-
"""
ats/unified_signal_ledger.py — 异动统一台账 V2（精简 3 表 + 独占 Spool + <1ms 原子去重 + T+1 退出引擎）

核心工程设计：
1. 3 张核心 SQLite 表 (WAL 模式 + 50ms busy_timeout):
   - events: 唯一事实时间线 (TK / ATS / HotPool / InStock / 交易回执)
   - alert_claims: 跨进程 <1ms 原子防重播租约表 (TK 与 ATS 双开每种渠道最多报一次)
   - route_scorecard: 基于真实历史 T+1/T+3 结算的信号源红黑榜记分卡
2. 进程独占追加 Spool (spool_{owner}_{trade_date}.jsonl):
   - 写事件不争抢 SQLite 写锁，绝不阻塞 UI 与实时行情计算
3. 实证红黑榜分级 (classify_signal_tier) 与 T+1 买后退出诊断 (evaluate_post_entry_exit_advice):
   - P0_PROTECT: 持仓止盈止损 / 顶部风险 / 逃顶风控（锁超时直接放行，绝不漏报）
   - P1_ACTION:  实证正期望红榜 (strong_auction_open / open_is_low / low_open_breakout / BREAKOUT_STAR / MINED_MA5_BREAKOUT_BUY 等)
   - P2_WATCH:   实证黑榜 (gap_up / pullback_upper / DEMOTED_TO_TREND) 与被 FusionShadow 硬否决的诱多/退潮杂毛（静默留痕不发声）
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from logger_utils import LoggerFactory

logger = LoggerFactory.getLogger("UnifiedSignalLedger")

# ---------------------------------------------------------------------------
# 1. 实证红黑榜分类与 Fusion 否决前移规则
# ---------------------------------------------------------------------------
P0_PROTECT_KINDS = frozenset({
    "SELL", "EXIT", "STOP_LOSS", "TAKE_PROFIT", "TIME_STOP",
    "top_signal", "bull_trap_exit", "RISK", "MARKET_ALERT",
    "卖出", "止损", "止盈", "清仓", "回撤止损", "VWAP_ESCAPE_SELL", "MA5_BREAKDOWN_STOP",
})

P1_REDLIST_KINDS = frozenset({
    "strong_auction_open",
    "open_is_low",
    "low_open_breakout",
    "BREAKOUT_STAR",
    "MINED_MA5_BREAKOUT_BUY",
    "MINED_MA5_SUPER_TREND",
    "OPEN_LOW_VWAP_CONFIRMED",
    "HOLD_SUPPORT_CONFIRMED",
    "RECLAIM_CONFIRMED",
    "TIDE_VANGUARD_LAUNCH",
    "AUCTION_SNIPER",
    "TAIL_LURKING",
    "funnel:auction_sniper",
    "funnel:tail_lurking",
    "BUY",
    "ADD",
    "买入",
    "加仓",
})

P2_RESOURCE_POOL_KINDS = frozenset({
    "FIRST_OBSERVED_BOTTOM",
    "FIRST_OBSERVED_TREND",
    "PROMOTED_TO_TREND",
    "PROMOTED_TO_CORE_LEADER",
    "DEMOTED_TO_TREND",
    "REARMED",
    "LEADER_SWITCH",
})

P2_BLACKLIST_KINDS = frozenset({
    "gap_up",
    "pullback_upper",
    "DEMOTED_TO_TREND",
})

FUSION_HARD_VETO_KEYWORDS = (
    "均线空头排列下行",
    "水下诱多",
    "退潮期非龙头",
    "低开破位杀跌",
    "严重水下",
    "禁止接飞刀",
    "禁止赌博",
)


def classify_signal_tier(
    signal_kind: str,
    action: str = "",
    message: str = "",
    fusion_veto_reason: str = "",
    is_holding: bool = False,
    dynamic_trap_routes: Optional[set] = None,
    regime_light: str = "",
) -> Tuple[str, str]:
    """将各类信号实时划分为 P0_PROTECT / P1_ACTION / P2_WATCH 三个行动级别。"""
    sk = str(signal_kind or "").strip()
    act = str(action or "").strip()
    act_u = act.upper()
    msg = str(message or "")
    veto = str(fusion_veto_reason or "").strip()

    # 1. 保护/风控/逃顶/持仓卖出：最高优先级 P0
    if (
        sk in P0_PROTECT_KINDS
        or act_u in ("SELL", "EXIT", "STOP_LOSS", "TAKE_PROFIT")
        or any(k in act for k in ("卖", "止损", "止盈", "清仓"))
        or any(k in msg for k in (
            "顶部风险", "破位止损", "回撤止损", "逃荒", "强砍",
            "极速止损", "趋势止损", "硬止损", "[风控优先]",
            "[Risk] 止损", "[Risk] 清仓", "强制清仓", "止损 仓位0%",
            "主升高位分歧", "趋势崩塌", "目标止盈", "减仓 价格连续低于",
            "[Risk] 卖出", "卖出 仓位",
        ))
    ):
        return "P0_PROTECT", "protect_or_exit"

    # 2. 非持仓多头信号命中 FusionShadow 硬否决：强行降噪为 P2_WATCH
    if not is_holding and veto and any(kw in veto for kw in FUSION_HARD_VETO_KEYWORDS):
        return "P2_WATCH", f"fusion_veto:{veto[:24]}"

    # 2.5 动态诱多杀跌门禁（近10日负期望路线或主杀红灯期追涨信号）
    if not is_holding and dynamic_trap_routes:
        if sk in dynamic_trap_routes or any(str(r).endswith(f":{sk}") for r in dynamic_trap_routes):
            return "P2_WATCH", "dynamic_trap_gate"
    if not is_holding and str(regime_light or "").upper() == "RED_DEFENSE":
        if sk in ("gap_up", "auction_high_open", "AUCTION_SNIPER", "BREAKOUT_STAR", "low_open_breakout"):
            return "P2_WATCH", "dynamic_trap_gate"

    # 3. 实证黑榜 / 资源池观察事件：降为 P2_WATCH
    if sk in P2_BLACKLIST_KINDS:
        return "P2_WATCH", "empirical_blacklist"
    if sk in P2_RESOURCE_POOL_KINDS:
        return "P2_WATCH", "resource_pool_observation"

    # 4. 实证红榜与高确定性买入动作：放行 P1_ACTION
    if sk in P1_REDLIST_KINDS or act_u in ("BUY", "ADD") or any(k in act for k in ("买入", "加仓")):
        return "P1_ACTION", "empirical_redlist"

    # 5. 默认普通观察 (ALERT / MOMENTUM 等无明确共振增强)
    return "P2_WATCH", "default_watch"


# ---------------------------------------------------------------------------
# 2. T+1 买后退出诊断引擎 (纯函数，不直接触发交易)
# ---------------------------------------------------------------------------
def _is_wide_limit_board(code: str) -> bool:
    """判定是否为 20cm/30cm 宽幅涨跌幅板块（创业板 300/301、科创板 688/689、北交所 920）。"""
    c6 = str(code or "").strip().zfill(6)
    return c6.startswith(("300", "301", "688", "689", "920"))


def evaluate_post_entry_exit_advice(
    code: str,
    entry_price: float,
    current_price: float,
    open_price: float = 0.0,
    vwap: float = 0.0,
    max_high_since_entry: float = 0.0,
    days_held: int = 1,
    hhmm_int: int = 1000,
    prev_close: float = 0.0,
    hard_stop_pct: Optional[float] = None,
    support_anchor: float = 0.0,
    prev_high: float = 0.0,
    below_support_bars: int = 0,
    rebound_failed: bool = False,
    sector_weakening: bool = False,
) -> Dict[str, Any]:
    """基于 A 股 T+1 实盘约束与历史实证，输出买后持仓退出诊断与持仓三态建议。"""
    c6 = str(code or "").strip().zfill(6)
    entry = float(entry_price or 0.0)
    curr = float(current_price or 0.0)
    hard_stop_threshold = (
        float(hard_stop_pct)
        if hard_stop_pct is not None
        else (-5.0 if _is_wide_limit_board(c6) else -3.5)
    )
    if entry <= 0.0 or curr <= 0.0:
        return {
            "code": c6,
            "action": "HOLD",
            "priority": "P2_WATCH",
            "reason": "invalid_price",
            "holding_state": "HOLD_INTACT",
            "hard_stop_threshold_pct": hard_stop_threshold,
            "pnl_pct": 0.0,
            "max_pnl_pct": 0.0,
        }

    pnl_pct = round((curr / entry - 1.0) * 100.0, 2)
    peak = max(float(max_high_since_entry or 0.0), curr, entry)
    max_pnl_pct = round((peak / entry - 1.0) * 100.0, 2)
    open_px = float(open_price or 0.0)
    vwap_px = float(vwap or 0.0)
    prev_c = float(prev_close or 0.0)
    open_pct = ((open_px / prev_c - 1.0) * 100.0) if (prev_c > 0.0 and open_px > 0.0) else 0.0
    supp_px = float(support_anchor or 0.0)
    prev_hi_px = float(prev_high or 0.0)

    def _res(action: str, priority: str, reason: str, holding_state: str = "HOLD_INTACT") -> Dict[str, Any]:
        return {
            "code": c6,
            "action": action,
            "priority": priority,
            "reason": reason,
            "holding_state": holding_state,
            "hard_stop_threshold_pct": hard_stop_threshold,
            "pnl_pct": pnl_pct,
            "max_pnl_pct": max_pnl_pct,
        }

    # 当日买入 T+0 锁定，绝不生成可卖指令
    if int(days_held) <= 0:
        return _res("HOLD", "P2_WATCH", "t1_locked_same_day", holding_state="T0_LOCKED")

    # 极端硬止损随时保护（即使在 09:30~09:44；区分 10cm -3.5% 与 20cm/30cm -5.0%）
    if pnl_pct <= hard_stop_threshold:
        return _res("STOP_LOSS", "P0_PROTECT", "hard_stop_loss", holding_state="HARD_STOP")

    # 09:30~09:44 开盘剧烈波动保护窗，杜绝 09:30:02 瞬间盲目割肉
    if 925 <= int(hhmm_int) < 945:
        return _res("HOLD", "P2_WATCH", "open_volatility_guard_0930_0945", holding_state="OPEN_GUARD")

    # 1. 高浮盈移动追踪止盈（最高浮盈 >= 10%：从最高浮盈回撤 35% 或跌破分时均线）
    if max_pnl_pct >= 10.0:
        if pnl_pct <= round(max_pnl_pct * 0.65, 2) or (vwap_px > 0.0 and curr < vwap_px):
            return _res("TAKE_PROFIT", "P0_PROTECT", "trailing_tp_high_gain", holding_state="EXIT_WARN")

    # 2. 中浮盈保本保护（曾浮盈 >= 5% 后回落至 <= +1.0%）
    if max_pnl_pct >= 5.0 and pnl_pct <= 1.0:
        return _res("TAKE_PROFIT", "P0_PROTECT", "breakeven_protect_tp", holding_state="EXIT_WARN")

    # 3. 09:45~10:15 早盘分流窗口
    if 945 <= int(hhmm_int) <= 1015:
        if open_pct >= 3.0 and vwap_px > 0.0 and curr < vwap_px and pnl_pct >= 1.5:
            return _res("TAKE_PROFIT", "P0_PROTECT", "high_open_break_vwap_tp", holding_state="EXIT_WARN")
        if (
            open_pct < 0.0
            and open_px > 0.0
            and curr < open_px
            and (vwap_px <= 0.0 or curr < vwap_px)
            and pnl_pct <= -2.0
        ):
            return _res("STOP_LOSS", "P0_PROTECT", "weak_low_open_stop", holding_state="EXIT_WARN")

    # 4. T+2 尾盘时间止损（持有 >= 2 天至 14:30 仍未脱离成本区 < +1.5%）
    if int(days_held) >= 2 and int(hhmm_int) >= 1430 and pnl_pct < 1.5:
        return _res("TIME_STOP", "P0_PROTECT", "t2_stagnation_time_stop", holding_state="EXIT_WARN")

    # 5. 个股结构失守退出（连续 >=2 根完整分钟跌破承接位且反抽未收复，伴随板块转弱或破 VWAP）
    if (
        supp_px > 0.0
        and curr < supp_px
        and int(below_support_bars) >= 2
        and bool(rebound_failed)
        and (bool(sector_weakening) or (vwap_px > 0.0 and curr < vwap_px))
    ):
        exit_act = "TAKE_PROFIT" if pnl_pct > 0.0 else "STOP_LOSS"
        return _res(exit_act, "P0_PROTECT", "structure_broken_exit", holding_state="EXIT_STRUCTURE_BROKEN")

    # 6. 持仓分歧观察态（板块转弱但个股仍守承接且站在有效 VWAP 之上：只观察紧盯失效位，绝不误杀）
    supp_intact = supp_px <= 0.0 or curr >= supp_px * 0.998
    vwap_intact = vwap_px <= 0.0 or curr >= vwap_px * 0.998
    if bool(sector_weakening) and supp_intact and vwap_intact:
        return _res("HOLD", "P2_WATCH", "sector_divergence_watch", holding_state="HOLD_DIVERGENCE")

    # 7. 持仓走强态（站稳昨高且站在有效 VWAP 之上，新开仓否决无权覆盖）
    if prev_hi_px > 0.0 and curr >= prev_hi_px and vwap_intact:
        return _res("HOLD", "P2_WATCH", "hold_structure_strong", holding_state="HOLD_STRONG")

    return _res("HOLD", "P2_WATCH", "hold_structure_intact", holding_state="HOLD_INTACT")


_EXIT_REASON_LABELS: Dict[str, str] = {
    "hard_stop_loss": "硬止损保护(浮亏达阈值)",
    "high_open_break_vwap_tp": "早盘高开破分时均线止盈",
    "weak_low_open_stop": "早盘低开破位弱势止损",
    "breakeven_protect_tp": "曾盈≥5%回落保本止盈",
    "trailing_tp_high_gain": "高浮盈≥10%移动追踪止盈",
    "t2_stagnation_time_stop": "T+2尾盘滞涨时间止损",
    "structure_broken_exit": "连续两分钟失守承接位且反抽未收复",
}


def _resolve_days_held(pos: Dict[str, Any], today_str: str) -> int:
    """保守推算持仓天数：优先显式 days_held / sellable_volume，日期缺失一律按 T+0 处理。"""
    explicit = pos.get("days_held")
    if explicit is not None and str(explicit).strip() != "":
        try:
            return max(0, int(explicit))
        except Exception:
            pass

    if "sellable_volume" in pos or "t1_locked_volume" in pos:
        try:
            sellable = float(pos.get("sellable_volume") or 0.0)
            if sellable <= 0.0:
                return 0
        except Exception:
            return 0
        day_diff = 1
        for k in ("entry_date", "buy_date", "entry_time"):
            raw = pos.get(k)
            if raw is None:
                continue
            d_str = raw.strftime("%Y-%m-%d") if isinstance(raw, datetime) else str(raw).strip()[:10]
            if len(d_str) == 10 and d_str[4] == "-" and d_str[7] == "-":
                try:
                    dt_entry = datetime.strptime(d_str, "%Y-%m-%d").date()
                    dt_today = datetime.strptime(today_str[:10], "%Y-%m-%d").date()
                    day_diff = max(1, (dt_today - dt_entry).days)
                    break
                except Exception:
                    pass
        return day_diff

    for k in ("entry_date", "buy_date", "entry_time"):
        raw = pos.get(k)
        if raw is None:
            continue
        if isinstance(raw, datetime):
            d_str = raw.strftime("%Y-%m-%d")
        else:
            s_val = str(raw).strip()
            d_str = s_val[:10] if (len(s_val) >= 10 and s_val[4] == "-" and s_val[7] == "-") else ""
        if d_str:
            try:
                dt_entry = datetime.strptime(d_str, "%Y-%m-%d").date()
                dt_today = datetime.strptime(today_str[:10], "%Y-%m-%d").date()
                diff = (dt_today - dt_entry).days
                return max(0, diff)
            except Exception:
                return 0
    return 0


def _pos_to_dict(raw_pos: Any, fallback_code: str = "") -> Dict[str, Any]:
    if isinstance(raw_pos, dict):
        d = dict(raw_pos)
    else:
        d = {
            "code": getattr(raw_pos, "code", fallback_code),
            "name": getattr(raw_pos, "name", ""),
            "entry_price": getattr(raw_pos, "entry_price", 0.0),
            "entry_time": getattr(raw_pos, "entry_time", None),
            "shares": getattr(raw_pos, "shares", 0),
            "current_price": getattr(raw_pos, "current_price", 0.0),
            "day_high": getattr(raw_pos, "day_high", 0.0),
            "max_high": getattr(raw_pos, "max_high", 0.0),
        }
    if not d.get("code") and fallback_code:
        d["code"] = fallback_code
    return d


def _extract_rt_fields(df_rt: Any, codes: set) -> Dict[str, Dict[str, Any]]:
    """仅按持仓代码从 df_rt 提取必需行情字段，零全表复制。"""
    if df_rt is None or not codes:
        return {}
    try:
        if getattr(df_rt, "empty", True):
            return {}
        has_code_col = "code" in df_rt.columns
        idx_vals = df_rt["code"].tolist() if has_code_col else df_rt.index.tolist()
        out: Dict[str, Dict[str, Any]] = {}
        for pos_i, raw_c in enumerate(idx_vals):
            c6 = str(raw_c or "").split(".", 1)[0].strip()
            digits = "".join(ch for ch in c6 if ch.isdigit())
            c6 = digits.zfill(6)[-6:] if digits else c6[:6]
            if c6 in codes and c6 not in out:
                out[c6] = df_rt.iloc[pos_i].to_dict()
                if len(out) == len(codes):
                    break
        return out
    except Exception:
        return {}


def inspect_positions_for_exit_alerts(
    positions: Dict[str, Any],
    price_map: Optional[Dict[str, float]] = None,
    df_rt: Any = None,
    today_str: Optional[str] = None,
    hhmm_int: Optional[int] = None,
    ledger: Optional["UnifiedSignalLedger"] = None,
    cooldown_sec: float = 600.0,
    owner: str = "TK",
    now_ts: Optional[float] = None,
    write_spool: bool = True,
) -> List[Dict[str, Any]]:
    """巡检当前持仓，生成 P0_PROTECT 退出诊断报警与 Spool 留痕（仅提示，绝不自动下单）。"""
    if not positions or not isinstance(positions, dict):
        return []

    ts_v = float(now_ts if now_ts is not None else time.time())
    lt = time.localtime(ts_v)
    day = str(today_str or time.strftime("%Y-%m-%d", lt))
    hhmm = int(hhmm_int) if hhmm_int is not None else (lt.tm_hour * 100 + lt.tm_min)

    norm_positions: List[Tuple[str, Dict[str, Any]]] = []
    target_codes: set = set()
    for raw_k, raw_v in positions.items():
        pd_item = _pos_to_dict(raw_v, str(raw_k or ""))
        c6 = str(pd_item.get("code") or raw_k or "").split(".", 1)[0].strip()
        digits = "".join(ch for ch in c6 if ch.isdigit())
        c6 = digits.zfill(6)[-6:] if digits else c6[:6]
        if not c6:
            continue
        vol = float(pd_item.get("shares") or pd_item.get("volume") or 0.0)
        ep = float(pd_item.get("entry_price") or pd_item.get("cost_price") or 0.0)
        if vol <= 0.0 or ep <= 0.0:
            continue
        norm_positions.append((c6, pd_item))
        target_codes.add(c6)

    if not norm_positions:
        return []

    rt_map = _extract_rt_fields(df_rt, target_codes)
    active_ledger = ledger
    if active_ledger is None:
        try:
            active_ledger = get_unified_ledger()
        except Exception:
            active_ledger = None

    alerts: List[Dict[str, Any]] = []
    for c6, pos in norm_positions:
        ep = float(pos.get("entry_price") or pos.get("cost_price") or 0.0)
        rt_row = rt_map.get(c6) or {}
        curr = float(
            (price_map or {}).get(c6)
            or rt_row.get("trade")
            or rt_row.get("price")
            or pos.get("current_price")
            or 0.0
        )
        if curr <= 0.0:
            continue

        open_px = float(pos.get("open_price") or pos.get("open") or rt_row.get("open") or 0.0)
        vwap_px = float(
            pos.get("vwap") or rt_row.get("vwap") or rt_row.get("nclose") or rt_row.get("twap") or 0.0
        )
        prev_c = float(
            pos.get("prev_close") or rt_row.get("lastp1d") or rt_row.get("llastp") or rt_row.get("pre_close") or 0.0
        )
        max_hi = max(
            float(pos.get("max_high") or 0.0),
            float(pos.get("day_high") or 0.0),
            float(rt_row.get("high") or 0.0),
            curr,
            ep,
        )
        days_held = _resolve_days_held(pos, day)

        advice = evaluate_post_entry_exit_advice(
            code=c6,
            entry_price=ep,
            current_price=curr,
            open_price=open_px,
            vwap=vwap_px,
            max_high_since_entry=max_hi,
            days_held=days_held,
            hhmm_int=hhmm,
            prev_close=prev_c,
        )
        if advice.get("action") not in ("TAKE_PROFIT", "STOP_LOSS", "TIME_STOP") or advice.get("priority") != "P0_PROTECT":
            continue

        reason_code = str(advice.get("reason") or "")
        group_key = f"exit:{reason_code}"
        if active_ledger is not None:
            if not active_ledger.claim_alert(
                c6,
                group_key,
                channel="voice",
                owner=owner,
                priority_tier="P0_PROTECT",
                ttl_sec=max(60.0, float(cooldown_sec)),
                trade_date=day,
                now_ts=ts_v,
            ):
                continue

            if write_spool:
                active_ledger.append_spool_event(
                    owner.lower(),
                    {
                        "event_id": f"exit:{c6}:{reason_code}:{int(ts_v)}",
                        "trade_date": day,
                        "ts": ts_v,
                        "source": "holding_exit_guard",
                        "code": c6,
                        "name": str(pos.get("name") or rt_row.get("name") or c6),
                        "route_id": f"exit_guard:{reason_code}",
                        "signal_kind": str(advice["action"]),
                        "priority_tier": "P0_PROTECT",
                        "price": curr,
                        "detail": {
                            "action": advice["action"],
                            "reason": _EXIT_REASON_LABELS.get(reason_code, reason_code),
                            "pnl_pct": advice["pnl_pct"],
                            "max_pnl_pct": advice["max_pnl_pct"],
                            "days_held": days_held,
                        },
                    },
                )

        name_str = str(pos.get("name") or rt_row.get("name") or c6).strip()
        if reason_code == "hard_stop_loss":
            hs_th = float(advice.get("hard_stop_threshold_pct") or -3.5)
            board_tag = "20cm" if _is_wide_limit_board(c6) else ""
            reason_cn = f"硬止损保护({board_tag}浮亏≤{hs_th:.1f}%)"
        else:
            reason_cn = _EXIT_REASON_LABELS.get(reason_code, reason_code)
        pnl_pct = float(advice.get("pnl_pct") or 0.0)
        act_cn = "止盈" if advice["action"] == "TAKE_PROFIT" else ("时间止损" if advice["action"] == "TIME_STOP" else "止损")
        msg = (
            f"🛡️ [持仓P0诊断·仅提示不自动下单] {name_str}({c6}) 建议{act_cn}: "
            f"{reason_cn} | 现价={curr:.2f} 成本={ep:.2f} 浮盈={pnl_pct:+.2f}% T+{days_held}"
        )
        voice_txt = f"持仓保护提醒，{name_str} {c6}，{reason_cn}，当前盈亏{pnl_pct:+.1f}%"

        alerts.append({
            "code": c6,
            "name": name_str,
            "action": advice["action"],
            "priority": "P0_PROTECT",
            "reason": reason_code,
            "reason_cn": reason_cn,
            "pnl_pct": pnl_pct,
            "max_pnl_pct": float(advice.get("max_pnl_pct") or 0.0),
            "price": curr,
            "entry_price": ep,
            "days_held": days_held,
            "message": msg,
            "voice_text": voice_txt,
        })

    return alerts


# ---------------------------------------------------------------------------
# 3. 精简 3 表统一台账 + 原子防重播 + 独占 Spool
# ---------------------------------------------------------------------------
def _is_pytest() -> bool:
    import sys
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _default_ledger_root() -> Path:
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "ats_test_signal_tracking"
    try:
        from sys_utils import get_app_root
        return Path(get_app_root()) / "logs" / "signal_tracking"
    except Exception:
        return Path.cwd() / "logs" / "signal_tracking"


def _is_trading_day(day_str: str) -> bool:
    """判断指定 YYYY-MM-DD 是否为交易日（优先日历，异常回退工作日）。"""
    d_norm = str(day_str or "").strip()[:10]
    if not d_norm:
        return False
    try:
        from JohnsonUtil import commonTips as cct
        return bool(cct.get_day_istrade_date(d_norm))
    except Exception:
        try:
            return datetime.strptime(d_norm, "%Y-%m-%d").weekday() < 5
        except Exception:
            return False


def _is_active_ledger_window(now_ts: float) -> bool:
    """统一台账活跃窗口：仅限交易日 09:15~15:20（其余时段零写入真呼吸）。"""
    lt = time.localtime(float(now_ts))
    today_s = time.strftime("%Y-%m-%d", lt)
    if not _is_trading_day(today_s):
        return False
    hhmm = lt.tm_hour * 100 + lt.tm_min
    return 915 <= hhmm <= 1520


class UnifiedSignalLedger:
    """精简 3 表异动统一台账，支持 <1ms 原子去重与零锁独占 Spool 追加。"""

    def __init__(self, db_path: Optional[str | Path] = None, spool_dir: Optional[str | Path] = None):
        if db_path is None:
            base = _default_ledger_root()
            self.db_path = base / "unified_ledger.db"
            self.spool_dir = Path(spool_dir) if spool_dir else (base / "spool")
        else:
            self.db_path = Path(db_path)
            self.spool_dir = Path(spool_dir) if spool_dir else (self.db_path.parent / "spool")
        self._lock = threading.Lock()
        self._last_ingest_ts: float = 0.0
        self._last_sync_ts: float = 0.0
        self._last_settled_day: str = ""
        self._last_eod_checked_day: str = ""
        self._startup_catchup_done: bool = False
        self._ingested_spool_sigs: Dict[str, Tuple[int, int]] = {}
        self._init_schema()

    def _connect(self, timeout: float = 0.05) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=timeout)
        conn.execute("PRAGMA busy_timeout=50")
        return conn

    def _init_schema(self) -> None:
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(str(self.db_path), timeout=2.0) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS events (
                        event_id TEXT PRIMARY KEY,
                        trade_date TEXT NOT NULL,
                        ts REAL NOT NULL,
                        source TEXT NOT NULL,
                        code TEXT NOT NULL,
                        name TEXT,
                        route_id TEXT,
                        signal_kind TEXT,
                        priority_tier TEXT,
                        price REAL,
                        detail_json TEXT,
                        t1_close_pnl_pct REAL,
                        t3_close_pnl_pct REAL,
                        settled_status TEXT DEFAULT 'PENDING'
                    );
                    CREATE INDEX IF NOT EXISTS idx_ul_events_day_code ON events(trade_date, code);
                    CREATE INDEX IF NOT EXISTS idx_ul_events_route ON events(route_id, settled_status);

                    CREATE TABLE IF NOT EXISTS alert_claims (
                        trade_date TEXT NOT NULL,
                        code TEXT NOT NULL,
                        group_key TEXT NOT NULL,
                        channel TEXT NOT NULL,
                        owner TEXT NOT NULL,
                        priority_tier TEXT,
                        claimed_at REAL NOT NULL,
                        expires_at REAL NOT NULL,
                        PRIMARY KEY (trade_date, code, group_key, channel)
                    );

                    CREATE TABLE IF NOT EXISTS route_scorecard (
                        route_id TEXT PRIMARY KEY,
                        window_days INTEGER,
                        sample_count INTEGER,
                        win_rate REAL,
                        avg_t1_high_pct REAL,
                        avg_t1_close_pct REAL,
                        avg_t3_close_pct REAL,
                        profit_factor REAL,
                        recommended_tier TEXT,
                        updated_at TEXT
                    );

                    CREATE TABLE IF NOT EXISTS alert_broadcasts (
                        alert_id TEXT PRIMARY KEY,
                        trade_date TEXT NOT NULL,
                        ts REAL NOT NULL,
                        owner TEXT NOT NULL,
                        source TEXT,
                        code TEXT,
                        name TEXT,
                        priority_tier TEXT,
                        priority_rank INTEGER,
                        score REAL,
                        trigger_price REAL,
                        trigger_pct REAL,
                        buyable_status TEXT,
                        market_regime TEXT,
                        delivery_status TEXT,
                        title TEXT,
                        reason TEXT,
                        voice_text TEXT,
                        detail_json TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_ul_alerts_day_ts ON alert_broadcasts(trade_date, ts DESC);
                    CREATE INDEX IF NOT EXISTS idx_ul_alerts_code ON alert_broadcasts(code, trade_date);

                    CREATE TABLE IF NOT EXISTS signal_outcomes (
                        event_id TEXT PRIMARY KEY,
                        trade_date TEXT NOT NULL,
                        code TEXT NOT NULL,
                        route_id TEXT,
                        trigger_price REAL,
                        buyable_status TEXT,
                        market_regime TEXT,
                        ret_5m REAL,
                        ret_15m REAL,
                        ret_30m REAL,
                        t0_close_pct REAL,
                        t1_open_pct REAL,
                        t1_high_pct REAL,
                        t1_close_pct REAL,
                        t3_close_pct REAL,
                        mfe_pct REAL,
                        mae_pct REAL,
                        is_gap_down INTEGER DEFAULT 0,
                        is_kill3 INTEGER DEFAULT 0,
                        is_bull_trap INTEGER DEFAULT 0,
                        settled_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_ul_outcomes_day_route ON signal_outcomes(trade_date, route_id);
                """)
                conn.commit()
        except Exception as exc:
            logger.debug("[UnifiedLedger] init schema skipped: %s", exc)

    def claim_alert(
        self,
        code: str,
        group_key: str,
        channel: str,
        owner: str,
        priority_tier: str = "P1_ACTION",
        ttl_sec: float = 600.0,
        trade_date: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> bool:
        """<1ms 跨进程原子抢占同股同渠道通知权；P0 保护组遇锁超时兜底放行，绝不漏报风控。"""
        now_v = float(now_ts if now_ts is not None else time.time())
        day = trade_date or time.strftime("%Y-%m-%d", time.localtime(now_v))
        code_norm = str(code or "").strip().zfill(6)
        gkey = str(group_key or "default").strip()[:64]
        chan = str(channel or "voice").strip().lower()
        exp_ts = now_v + max(1.0, float(ttl_sec))

        try:
            with self._connect(timeout=0.05) as conn:
                conn.execute(
                    """
                    DELETE FROM alert_claims
                    WHERE trade_date = ? AND code = ? AND group_key = ? AND channel = ?
                      AND expires_at <= ?
                    """,
                    (day, code_norm, gkey, chan, now_v),
                )
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO alert_claims
                    (trade_date, code, group_key, channel, owner, priority_tier, claimed_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (day, code_norm, gkey, chan, owner, priority_tier, now_v, exp_ts),
                )
                conn.commit()
                return int(cur.rowcount or 0) == 1
        except Exception as exc:
            logger.debug("[UnifiedLedger] claim_alert fallback (%s/%s): %s", code_norm, chan, exc)
            return priority_tier == "P0_PROTECT"

    _EXPLICIT_PRICE_RE = re.compile(r"(?:现价|触发价|最新价|价格)[:=]\s*([0-9]+(?:\.[0-9]+)?)")

    @classmethod
    def _extract_explicit_price(cls, text: str) -> float:
        """从文本描述中提取显式价格标签，未命中返回 0.0。"""
        if not text:
            return 0.0
        m = cls._EXPLICIT_PRICE_RE.search(str(text))
        if m:
            try:
                v = float(m.group(1))
                return v if v > 0.0 else 0.0
            except Exception:
                return 0.0
        return 0.0

    def append_spool_event(self, owner: str, event: Dict[str, Any]) -> bool:
        """向本进程/本端独占 Spool JSONL 文件追加最小事实，零 SQLite 写锁竞争。"""
        try:
            self.spool_dir.mkdir(parents=True, exist_ok=True)
            ev_out = dict(event)
            if float(ev_out.get("price") or 0.0) <= 0.0:
                det = ev_out.get("detail") if isinstance(ev_out.get("detail"), dict) else {}
                px_fallback = self._extract_explicit_price(
                    f"{det.get('reason') or ''} {det.get('tier_reason') or ''}"
                )
                if px_fallback > 0.0:
                    ev_out["price"] = px_fallback
            ts_val = float(ev_out.get("ts") or time.time())
            day = str(ev_out.get("trade_date") or time.strftime("%Y-%m-%d", time.localtime(ts_val)))
            safe_owner = "".join(ch for ch in str(owner or "app").lower() if ch.isalnum() or ch in ("_", "-"))
            path = self.spool_dir / f"spool_{safe_owner}_{day}.jsonl"
            line = json.dumps(ev_out, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)
            return True
        except Exception as exc:
            logger.debug("[UnifiedLedger] append_spool_event skipped: %s", exc)
            return False

    @staticmethod
    def _spool_day_part(filename: str) -> str:
        """从 spool_*.jsonl / .jsonl.zst / .jsonl.gz 中可靠提取 YYYY-MM-DD 日期后缀。"""
        base = str(filename or "")
        for suf in (".zst", ".gz", ".jsonl"):
            if base.lower().endswith(suf):
                base = base[: -len(suf)]
        return base.rsplit("_", 1)[-1]

    def append_alert_spool(self, owner: str, record: Dict[str, Any]) -> bool:
        """向本端独占报警回放 Spool 追加紧凑记录（量化浮点 + 省略空值/零值辅助字段），零锁阻塞。"""
        try:
            self.spool_dir.mkdir(parents=True, exist_ok=True)
            ts_val = round(float(record.get("ts") or time.time()), 3)
            day = str(record.get("trade_date") or time.strftime("%Y-%m-%d", time.localtime(ts_val)))
            safe_owner = "".join(ch for ch in str(owner or "app").lower() if ch.isalnum() or ch in ("_", "-"))
            owner_val = str(record.get("owner") or safe_owner)
            code_val = str(record.get("code") or "")
            aid = record.get("alert_id") or (
                f"al:{safe_owner}:{day}:{code_val.zfill(6)}:{int(ts_val * 1000)}:"
                f"{hash(str(record.get('reason') or '')) & 0xffff:04x}"
            )
            ev_out: Dict[str, Any] = {
                "alert_id": aid,
                "trade_date": day,
                "ts": ts_val,
                "owner": owner_val,
                "source": str(record.get("source") or ""),
                "code": code_val,
                "name": str(record.get("name") or ""),
                "priority_tier": str(record.get("priority_tier") or "P2_WATCH"),
                "priority_rank": int(record.get("priority_rank") or 3),
                "score": round(float(record.get("score") or 0.0), 1),
                "delivery_status": str(record.get("delivery_status") or "DELIVERED"),
                "reason": str(record.get("reason") or ""),
            }
            if record.get("time_str"):
                ev_out["time_str"] = str(record["time_str"])
            tp = round(float(record.get("trigger_price") or record.get("price") or 0.0), 2)
            if tp != 0.0:
                ev_out["trigger_price"] = tp
            tpct = round(float(record.get("trigger_pct") or 0.0), 2)
            if tpct != 0.0:
                ev_out["trigger_pct"] = tpct
            for opt_k in ("buyable_status", "market_regime", "title", "voice_text"):
                val_s = str(record.get(opt_k) or "")
                if val_s:
                    ev_out[opt_k] = val_s
            det = record.get("detail")
            if isinstance(det, dict) and det:
                ev_out["detail"] = det
            if record.get("enqueued_ts") is not None:
                enq_v = round(float(record["enqueued_ts"]), 3)
                if abs(enq_v - ts_val) >= 0.001:
                    ev_out["enqueued_ts"] = enq_v

            path = self.spool_dir / f"spool_alerts_{safe_owner}_{day}.jsonl"
            line = json.dumps(ev_out, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)
            return True
        except Exception as exc:
            logger.debug("[UnifiedLedger] append_alert_spool skipped: %s", exc)
            return False

    def _scan_dirty_spools(
        self,
        max_files: int = 200,
        *,
        only_changed: bool = True,
    ) -> Tuple[List[Path], List[Path], Dict[str, Tuple[int, int]]]:
        """O(1) stat 扫描 Spool 目录（支持 .jsonl / .jsonl.zst / .jsonl.gz），仅返回变更文件。"""
        if not self.spool_dir.is_dir():
            return [], [], {}
        all_spool = sorted(
            {
                p
                for pat in ("spool_*.jsonl", "spool_*.jsonl.zst", "spool_*.jsonl.gz")
                for p in self.spool_dir.glob(pat)
            },
            key=lambda p: p.name,
        )
        sigs: Dict[str, Tuple[int, int]] = {}
        dirty_events: List[Path] = []
        dirty_alerts: List[Path] = []
        limit = max(0, int(max_files))
        with self._lock:
            known_sigs = dict(self._ingested_spool_sigs)

        for fp in all_spool:
            try:
                st = fp.stat()
                sig = (int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                continue
            sigs[fp.name] = sig
            if only_changed and known_sigs.get(fp.name) == sig:
                continue
            if fp.name.startswith("spool_alerts_"):
                if len(dirty_alerts) < limit:
                    dirty_alerts.append(fp)
            else:
                if len(dirty_events) < limit:
                    dirty_events.append(fp)
        return dirty_events, dirty_alerts, sigs

    def _has_prunable_ingested_spools(self, now_ts: float, prune_older_days: int = 7) -> bool:
        """纯内存+stat 检查是否存在已成功入库且超过保留天数的旧 Spool（兼容 .jsonl/.zst/.gz）。"""
        if not self.spool_dir.is_dir():
            return False
        with self._lock:
            known = dict(self._ingested_spool_sigs)
        if not known:
            return False
        keep_days = max(1, int(prune_older_days))
        cutoff_day = time.strftime("%Y-%m-%d", time.localtime(float(now_ts) - keep_days * 86400))
        today_str = time.strftime("%Y-%m-%d", time.localtime(float(now_ts)))
        for name in known:
            day_part = self._spool_day_part(name)
            if (
                len(day_part) == 10
                and day_part[4] == "-"
                and day_part[7] == "-"
                and day_part < cutoff_day
                and day_part != today_str
            ):
                if (self.spool_dir / name).exists():
                    return True
        return False

    def has_pending_maintenance_work(
        self,
        now_ts: Optional[float] = None,
        *,
        prune_older_days: int = 7,
    ) -> bool:
        """纯只读零 SQLite 写入检测：仅在存在真正待办工作时返回 True。"""
        now_v = float(now_ts if now_ts is not None else time.time())
        if not self._startup_catchup_done:
            return True
        lt = time.localtime(now_v)
        today_s = time.strftime("%Y-%m-%d", lt)
        hhmm = lt.tm_hour * 100 + lt.tm_min
        if _is_trading_day(today_s) and hhmm >= 1506 and self._last_settled_day != today_s:
            return True
        dirty_events, dirty_alerts, _ = self._scan_dirty_spools(max_files=1, only_changed=True)
        if dirty_events or dirty_alerts:
            return True
        if _is_active_ledger_window(now_v):
            return self._has_prunable_ingested_spools(now_v, prune_older_days=prune_older_days)
        return False

    def ingest_spools(self, max_files: int = 60, *, only_changed: bool = True) -> Dict[str, Any]:
        """单线程将独占 Spool 增量归并写入 events 表与 alert_broadcasts 表（未变更文件 O(1) 跳过）。"""
        if not self.spool_dir.is_dir():
            return {"files": 0, "inserted": 0, "duplicates": 0, "alerts_inserted": 0, "processed_files": []}
        files, alert_files, sigs = self._scan_dirty_spools(max_files=max_files, only_changed=only_changed)
        processed_files: List[str] = [p.name for p in files] + [p.name for p in alert_files]
        if not files and not alert_files:
            with self._lock:
                already_ingested = sorted(k for k in self._ingested_spool_sigs if k in sigs)
            return {
                "files": 0,
                "inserted": 0,
                "duplicates": 0,
                "alerts_inserted": 0,
                "processed_files": already_ingested,
            }

        from ats.fusion.shadow_compression import DECOMPRESS_ERRORS, open_text_auto

        parsed_items: List[Dict[str, Any]] = []
        for fp in files:
            try:
                with open_text_auto(str(fp), encoding="utf-8") as f:
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            ev = json.loads(raw)
                        except Exception:
                            continue
                        eid = str(ev.get("event_id") or "")
                        if not eid:
                            continue
                        ts_v = float(ev.get("ts") or 0.0)
                        day = str(ev.get("trade_date") or time.strftime("%Y-%m-%d", time.localtime(ts_v or time.time())))
                        det = ev.get("detail") if isinstance(ev.get("detail"), dict) else {}
                        px_v = float(ev.get("price") or 0.0)
                        reason_txt = f"{det.get('reason') or ''} {det.get('tier_reason') or ''}".strip()
                        if px_v <= 0.0 and reason_txt:
                            px_v = self._extract_explicit_price(reason_txt)
                        parsed_items.append({
                            "eid": eid,
                            "day": day,
                            "ts": ts_v,
                            "source": str(ev.get("source") or ""),
                            "code": str(ev.get("code") or "").zfill(6),
                            "name": str(ev.get("name") or ""),
                            "route_id": str(ev.get("route_id") or ""),
                            "signal_kind": str(ev.get("signal_kind") or ""),
                            "priority_tier": str(ev.get("priority_tier") or "P2_WATCH"),
                            "price": px_v,
                            "reason": reason_txt,
                            "detail_json": json.dumps(det, ensure_ascii=False, separators=(",", ":")),
                        })
            except (OSError, *DECOMPRESS_ERRORS) as exc:
                logger.warning("[UnifiedLedger] 读取/解压事件 spool 失败，已跳过 %s: %s", fp.name, exc)
                continue

        if not parsed_items and not alert_files:
            with self._lock:
                for p in files:
                    if p.name in sigs:
                        self._ingested_spool_sigs[p.name] = sigs[p.name]
                ingested_names = sorted(set(processed_files) | {k for k in self._ingested_spool_sigs if k in sigs})
            return {
                "files": len(files),
                "inserted": 0,
                "duplicates": 0,
                "alerts_inserted": 0,
                "processed_files": ingested_names,
            }

        missing_days = sorted({it["day"] for it in parsed_items if it["price"] <= 0.0 and it["day"]})
        if missing_days:
            ts_path = self._resolve_sibling_trading_db()
            if ts_path is not None:
                resolver = self._build_price_resolver(ts_path, min_day=missing_days[0], max_day=missing_days[-1])
                for it in parsed_items:
                    if it["price"] <= 0.0:
                        px_r = resolver(it["day"], it["code"], ts_unix=it["ts"], reason=it["reason"])
                        if px_r > 0.0:
                            it["price"] = px_r

        rows: List[Tuple[Any, ...]] = [
            (
                it["eid"],
                it["day"],
                it["ts"],
                it["source"],
                it["code"],
                it["name"],
                it["route_id"],
                it["signal_kind"],
                it["priority_tier"],
                it["price"],
                it["detail_json"],
            )
            for it in parsed_items
        ]

        inserted = 0
        alerts_inserted = 0
        if rows:
            with sqlite3.connect(str(self.db_path), timeout=5.0) as conn:
                before = conn.total_changes
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO events
                    (event_id, trade_date, ts, source, code, name, route_id, signal_kind, priority_tier, price, detail_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                conn.commit()
                inserted = conn.total_changes - before

        # 同步归并 spool_alerts_*.jsonl(.zst/.gz) -> alert_broadcasts
        alert_rows: List[Tuple[Any, ...]] = []
        for fp in alert_files:
            try:
                with open_text_auto(str(fp), encoding="utf-8") as f:
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            rec = json.loads(raw)
                        except Exception:
                            continue
                        aid = str(rec.get("alert_id") or "")
                        if not aid:
                            continue
                        ts_v = float(rec.get("ts") or 0.0)
                        day = str(rec.get("trade_date") or time.strftime("%Y-%m-%d", time.localtime(ts_v or time.time())))
                        det = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
                        alert_rows.append((
                            aid,
                            day,
                            ts_v,
                            str(rec.get("owner") or ""),
                            str(rec.get("source") or ""),
                            str(rec.get("code") or "").zfill(6) if rec.get("code") else "",
                            str(rec.get("name") or ""),
                            str(rec.get("priority_tier") or "P2_WATCH"),
                            int(rec.get("priority_rank") or 3),
                            float(rec.get("score") or 0.0),
                            float(rec.get("trigger_price") or rec.get("price") or 0.0),
                            float(rec.get("trigger_pct") or 0.0),
                            str(rec.get("buyable_status") or ""),
                            str(rec.get("market_regime") or ""),
                            str(rec.get("delivery_status") or "DELIVERED"),
                            str(rec.get("title") or ""),
                            str(rec.get("reason") or ""),
                            str(rec.get("voice_text") or ""),
                            json.dumps(det, ensure_ascii=False, separators=(",", ":")),
                        ))
            except (OSError, *DECOMPRESS_ERRORS) as exc:
                logger.warning("[UnifiedLedger] 读取/解压报警 spool 失败，已跳过 %s: %s", fp.name, exc)
                continue

        if alert_rows:
            with sqlite3.connect(str(self.db_path), timeout=5.0) as conn:
                before_a = conn.total_changes
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO alert_broadcasts
                    (alert_id, trade_date, ts, owner, source, code, name, priority_tier, priority_rank,
                     score, trigger_price, trigger_pct, buyable_status, market_regime, delivery_status,
                     title, reason, voice_text, detail_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    alert_rows,
                )
                conn.commit()
                alerts_inserted = conn.total_changes - before_a

        with self._lock:
            for p in files + alert_files:
                if p.name in sigs:
                    self._ingested_spool_sigs[p.name] = sigs[p.name]
            ingested_names = sorted(set(processed_files) | {k for k in self._ingested_spool_sigs if k in sigs})

        return {
            "files": len(files) + len(alert_files),
            "inserted": inserted,
            "duplicates": max(0, len(rows) - inserted),
            "alerts_inserted": alerts_inserted,
            "processed_files": ingested_names,
        }

    def compress_historical_spools(
        self,
        *,
        keep_raw_days: int = 1,
        zstd_level: int = 6,
        now_ts: Optional[float] = None,
        allow_untracked: bool = False,
    ) -> Dict[str, Any]:
        """将已入库的历史明文 spool_*.jsonl 流式校验压缩为 .zst（或 .gz），绝不触碰当日热文件。"""
        from ats.fusion.shadow_compression import HAS_ZSTD, compress_file_verified, preferred_ext

        if not self.spool_dir.is_dir():
            return {"compressed_files": 0, "bytes_before": 0, "bytes_after": 0, "saved_bytes": 0, "codec": "zst" if HAS_ZSTD else "gz"}
        now_v = float(now_ts if now_ts is not None else time.time())
        keep_days = max(1, int(keep_raw_days))
        today_s = time.strftime("%Y-%m-%d", time.localtime(now_v))
        cutoff_day = time.strftime("%Y-%m-%d", time.localtime(now_v - (keep_days - 1) * 86400))
        ext = preferred_ext()

        with self._lock:
            known = dict(self._ingested_spool_sigs)

        compressed = 0
        bytes_before = 0
        bytes_after = 0
        for fp in sorted(self.spool_dir.glob("spool_*.jsonl")):
            day_part = self._spool_day_part(fp.name)
            if not (len(day_part) == 10 and day_part[4] == "-" and day_part[7] == "-"):
                continue
            # 严格跳过今日及保留窗口内的热文件
            if day_part >= today_s or day_part >= cutoff_day:
                continue
            try:
                st = fp.stat()
                sig = (int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                continue
            if not allow_untracked and known.get(fp.name) != sig:
                continue
            target = fp.with_name(fp.name + ext)
            if target.exists():
                continue
            try:
                info = compress_file_verified(
                    str(fp),
                    str(target),
                    use_zstd=True,
                    level=zstd_level,
                )
                os.unlink(fp)
                t_st = target.stat()
                with self._lock:
                    self._ingested_spool_sigs.pop(fp.name, None)
                    self._ingested_spool_sigs[target.name] = (int(t_st.st_mtime_ns), int(t_st.st_size))
                compressed += 1
                bytes_before += int(info.get("source_bytes") or 0)
                bytes_after += int(info.get("archive_bytes") or 0)
            except Exception as exc:
                logger.warning("[UnifiedLedger] 压缩历史 spool 失败 %s: %s", fp.name, exc)

        return {
            "compressed_files": compressed,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "saved_bytes": max(0, bytes_before - bytes_after),
            "codec": "zst" if HAS_ZSTD else "gz",
        }

    def ingest_spools_throttled(
        self,
        min_interval_sec: float = 15.0,
        max_files: int = 200,
        prune_older_days: int = 7,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """带节流保护的 Spool 归并；仅清理本次或此前已成功导入且超过保留天数的旧 Spool（绝不误删未导入积压文件）。"""
        now_v = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            if (now_v - self._last_ingest_ts) < max(0.0, float(min_interval_sec)):
                return {"skipped": 1, "files": 0, "inserted": 0, "duplicates": 0, "pruned": 0, "processed_files": []}
            self._last_ingest_ts = now_v

        res = self.ingest_spools(max_files=max_files, only_changed=True)
        processed_set = set(res.get("processed_files") or ())
        pruned = 0
        try:
            keep_days = max(1, int(prune_older_days))
            cutoff_day = time.strftime("%Y-%m-%d", time.localtime(now_v - keep_days * 86400))
            today_str = time.strftime("%Y-%m-%d", time.localtime(now_v))
            if self.spool_dir.is_dir() and processed_set:
                prune_candidates = sorted(
                    {
                        p
                        for pat in ("spool_*.jsonl", "spool_*.jsonl.zst", "spool_*.jsonl.gz")
                        for p in self.spool_dir.glob(pat)
                    },
                    key=lambda p: p.name,
                )
                for fp in prune_candidates:
                    if fp.name not in processed_set:
                        continue
                    day_part = self._spool_day_part(fp.name)
                    if (
                        len(day_part) == 10
                        and day_part[4] == "-"
                        and day_part[7] == "-"
                        and day_part < cutoff_day
                        and day_part != today_str
                    ):
                        try:
                            fp.unlink()
                            with self._lock:
                                self._ingested_spool_sigs.pop(fp.name, None)
                            pruned += 1
                        except OSError:
                            pass
        except Exception as exc:
            logger.debug("[UnifiedLedger] prune old spools skipped: %s", exc)
        res["skipped"] = 0
        res["pruned"] = pruned
        return res

    def _resolve_sibling_trading_db(
        self,
        trading_signals_db: Optional[str | Path] = None,
        ss_path: Optional[Path] = None,
    ) -> Optional[Path]:
        """按显式路径、同目录兄弟库、台账上级目录及运行根目录顺序只读探测 trading_signals.db。"""
        candidates: List[Path] = []
        if trading_signals_db:
            candidates.append(Path(trading_signals_db))
        if ss_path is not None:
            candidates.append(Path(ss_path).parent / "trading_signals.db")
        if self.db_path.parent.name == "signal_tracking" and self.db_path.parent.parent.name == "logs":
            candidates.append(self.db_path.parent.parent.parent / "trading_signals.db")
        if not _is_pytest():
            try:
                from sys_utils import get_app_root
                candidates.append(Path(get_app_root()) / "trading_signals.db")
            except Exception:
                pass
        for cand in candidates:
            try:
                if cand.is_file():
                    return cand
            except Exception:
                continue
        return None

    def _build_price_resolver(
        self,
        ts_path: Optional[Path],
        min_day: str,
        max_day: str = "",
    ):
        """从 trading_signals.db 只读构建 (day, code, ts_unix, ts_str, reason) -> price 解析器。"""
        _explicit_price_re = re.compile(r"(?:现价|触发价|最新价|价格)[:=]\s*([0-9]+(?:\.[0-9]+)?)")
        live_map: Dict[Tuple[str, str], List[Tuple[int, float]]] = defaultdict(list)
        static_map: Dict[Tuple[str, str], float] = {}

        def _hhmmss_to_sec(s: str) -> int:
            txt = str(s or "").strip()
            if len(txt) >= 19 and txt[10] in (" ", "T"):
                txt = txt[11:19]
            elif len(txt) > 8:
                txt = txt[:8]
            parts = txt.split(":")
            if len(parts) != 3:
                return -1
            try:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            except Exception:
                return -1

        if ts_path is not None and ts_path.is_file() and min_day:
            ts_conn: Optional[sqlite3.Connection] = None
            try:
                ts_conn = sqlite3.connect(f"file:{ts_path}?mode=ro", uri=True, timeout=2.0)
                existing_tables = {
                    str(r[0])
                    for r in ts_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                    if r and r[0]
                }
                upper_bound = max_day or "9999-12-31"
                if "live_signal_history" in existing_tables:
                    rows = ts_conn.execute(
                        """
                        SELECT substr(timestamp, 1, 10) AS d,
                               code,
                               substr(timestamp, 12, 8) AS hms,
                               price
                        FROM live_signal_history
                        WHERE price > 0
                          AND length(COALESCE(timestamp, '')) >= 10
                          AND substr(timestamp, 1, 10) BETWEEN ? AND ?
                        """,
                        (min_day, upper_bound),
                    ).fetchall()
                    for d, c, hms, p in rows:
                        code6 = str(c or "").strip().zfill(6)
                        if not code6 or not d:
                            continue
                        sec = _hhmmss_to_sec(str(hms or ""))
                        px = float(p or 0.0)
                        if px > 0.0:
                            live_map[(str(d), code6)].append((sec, px))

                for tbl_sql in (
                    (
                        "signal_history",
                        "SELECT substr(date, 1, 10) AS d, code, price FROM signal_history "
                        "WHERE price > 0 AND length(COALESCE(date, '')) >= 10 AND substr(date, 1, 10) BETWEEN ? AND ?",
                    ),
                    (
                        "selection_history",
                        "SELECT substr(date, 1, 10) AS d, code, price FROM selection_history "
                        "WHERE price > 0 AND length(COALESCE(date, '')) >= 10 AND substr(date, 1, 10) BETWEEN ? AND ?",
                    ),
                    (
                        "signal_performance_journal",
                        "SELECT substr(timestamp, 1, 10) AS d, code, entry_price FROM signal_performance_journal "
                        "WHERE entry_price > 0 AND length(COALESCE(timestamp, '')) >= 10 AND substr(timestamp, 1, 10) BETWEEN ? AND ?",
                    ),
                ):
                    tname, sql = tbl_sql
                    if tname not in existing_tables:
                        continue
                    for d, c, p in ts_conn.execute(sql, (min_day, upper_bound)).fetchall():
                        code6 = str(c or "").strip().zfill(6)
                        px = float(p or 0.0)
                        if d and code6 and px > 0.0:
                            static_map.setdefault((str(d), code6), px)
            except Exception as exc:
                logger.debug("[UnifiedLedger] load trading_signals price map skipped: %s", exc)
            finally:
                if ts_conn is not None:
                    try:
                        ts_conn.close()
                    except Exception:
                        pass

        def _resolve(
            day: str,
            code: str,
            ts_unix: float = 0.0,
            ts_str: str = "",
            reason: str = "",
        ) -> float:
            d = str(day or "").strip()[:10]
            c6 = str(code or "").strip().zfill(6)
            pts = live_map.get((d, c6))
            if pts:
                target_sec = _hhmmss_to_sec(ts_str)
                if target_sec < 0 and ts_unix > 0.0:
                    try:
                        lt = time.localtime(ts_unix)
                        target_sec = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
                    except Exception:
                        target_sec = -1
                if target_sec >= 0:
                    past = [item for item in pts if 0 <= item[0] <= target_sec]
                    if past:
                        return max(past, key=lambda item: item[0])[1]
                else:
                    return pts[-1][1]
            st_px = static_map.get((d, c6))
            if st_px and st_px > 0.0:
                return st_px
            if reason:
                m = _explicit_price_re.search(reason)
                if m:
                    try:
                        val = float(m.group(1))
                        if 0.0 < val < 10000.0:
                            return val
                    except Exception:
                        pass
            return 0.0

        return _resolve

    def repair_missing_prices_from_trading_db(
        self,
        trading_signals_db: Optional[str | Path] = None,
        min_day: Optional[str] = None,
        trade_date: Optional[str] = None,
        limit_rows: int = 10000,
    ) -> Dict[str, int]:
        """按日期与股票代码为 events 表中 price<=0 的历史/当日记录补全触发参考价。"""
        if not self.db_path.is_file():
            return {"checked": 0, "updated": 0}

        ro_conn: Optional[sqlite3.Connection] = None
        missing_rows: List[Tuple[Any, ...]] = []
        try:
            ro_conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0)
            where_parts = ["(price IS NULL OR price <= 0)"]
            params: List[Any] = []
            if trade_date:
                where_parts.append("trade_date = ?")
                params.append(str(trade_date).strip()[:10])
            elif min_day:
                where_parts.append("trade_date >= ?")
                params.append(str(min_day).strip()[:10])
            params.append(max(1, int(limit_rows)))
            missing_rows = ro_conn.execute(
                f"""
                SELECT event_id, trade_date, ts, code, detail_json
                FROM events
                WHERE {' AND '.join(where_parts)}
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        except Exception as exc:
            logger.debug("[UnifiedLedger] repair missing price scan skipped: %s", exc)
            return {"checked": 0, "updated": 0}
        finally:
            if ro_conn is not None:
                try:
                    ro_conn.close()
                except Exception:
                    pass

        if not missing_rows:
            return {"checked": 0, "updated": 0}

        days = [str(r[1]) for r in missing_rows if r and r[1]]
        if not days:
            return {"checked": len(missing_rows), "updated": 0}
        ts_path = self._resolve_sibling_trading_db(trading_signals_db)
        resolver = self._build_price_resolver(ts_path, min_day=min(days), max_day=max(days))

        updates: List[Tuple[float, str]] = []
        for eid, ev_day, ts_v, code, detail_raw in missing_rows:
            reason_s = ""
            if detail_raw:
                try:
                    parsed = json.loads(detail_raw)
                    if isinstance(parsed, dict):
                        reason_s = str(parsed.get("reason") or "")
                except Exception:
                    pass
            px = resolver(str(ev_day or ""), str(code or ""), ts_unix=float(ts_v or 0.0), reason=reason_s)
            if px > 0.0:
                updates.append((px, str(eid)))

        if not updates:
            return {"checked": len(missing_rows), "updated": 0}

        updated = 0
        w_conn: Optional[sqlite3.Connection] = None
        try:
            w_conn = sqlite3.connect(str(self.db_path), timeout=3.0)
            before = w_conn.total_changes
            w_conn.executemany(
                "UPDATE events SET price = ? WHERE event_id = ? AND (price IS NULL OR price <= 0)",
                updates,
            )
            w_conn.commit()
            updated = max(0, w_conn.total_changes - before)
        except Exception as exc:
            logger.debug("[UnifiedLedger] repair missing price write skipped: %s", exc)
        finally:
            if w_conn is not None:
                try:
                    w_conn.close()
                except Exception:
                    pass
        return {"checked": len(missing_rows), "updated": updated}

    def backfill_events_from_signal_db(
        self,
        signal_strategy_db: str | Path,
        lookback_days: int = 14,
        limit_rows: int = 5000,
        trading_signals_db: Optional[str | Path] = None,
    ) -> Dict[str, int]:
        """从 signal_strategy.db 的 signal_message 幂等回填最近 N 个交易日异动至 events 表，并关联补全触发价。"""
        ss_path = Path(signal_strategy_db)
        if not ss_path.is_file():
            return {"scanned": 0, "inserted": 0, "updated": 0, "days": 0}

        ro_conn: Optional[sqlite3.Connection] = None
        day_list: List[str] = []
        raw_rows: List[Tuple[Any, ...]] = []
        try:
            ro_conn = sqlite3.connect(f"file:{ss_path}?mode=ro", uri=True, timeout=2.0)
            days_q = ro_conn.execute(
                """
                SELECT DISTINCT substr(timestamp, 1, 10) AS d
                FROM signal_message
                WHERE length(trim(COALESCE(timestamp, ''))) >= 10
                ORDER BY d DESC
                LIMIT ?
                """,
                (max(1, int(lookback_days)),),
            ).fetchall()
            day_list = [str(r[0]) for r in days_q if r and r[0]]
            if not day_list:
                return {"scanned": 0, "inserted": 0, "updated": 0, "days": 0}
            min_day = min(day_list)
            raw_rows = ro_conn.execute(
                """
                SELECT id, timestamp, code, name, signal_type, source, reason, score
                FROM signal_message
                WHERE length(trim(COALESCE(timestamp, ''))) >= 10
                  AND substr(timestamp, 1, 10) >= ?
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                (min_day, max(100, int(limit_rows))),
            ).fetchall()
        except Exception as exc:
            logger.debug("[UnifiedLedger] backfill read skipped: %s", exc)
            return {"scanned": 0, "inserted": 0, "updated": 0, "days": 0}
        finally:
            if ro_conn is not None:
                try:
                    ro_conn.close()
                except Exception:
                    pass

        min_day = min(day_list)
        max_day = max(day_list)
        ts_path = self._resolve_sibling_trading_db(trading_signals_db, ss_path=ss_path)
        price_resolver = self._build_price_resolver(ts_path, min_day=min_day, max_day=max_day)

        to_insert: List[Tuple[Any, ...]] = []
        price_updates: List[Tuple[float, str]] = []
        for row_id, ts_str, code, name, stype, src, reason, score_v in raw_rows:
            ts_clean = str(ts_str or "").strip()
            day = ts_clean[:10]
            ts_unix = 0.0
            try:
                if len(ts_clean) >= 19:
                    ts_unix = datetime.strptime(ts_clean[:19], "%Y-%m-%d %H:%M:%S").timestamp()
                elif len(ts_clean) >= 10:
                    ts_unix = datetime.strptime(ts_clean[:10], "%Y-%m-%d").timestamp()
            except Exception:
                ts_unix = 0.0

            code6 = str(code or "").strip().zfill(6)
            src_s = str(src or "live_strategy").strip() or "live_strategy"
            st_s = str(stype or "ALERT").strip() or "ALERT"
            reason_s = str(reason or "").strip()
            tier, tier_reason = classify_signal_tier(st_s, message=reason_s)
            detail = {"reason": reason_s or st_s, "tier_reason": tier_reason}
            if score_v is not None:
                try:
                    detail["score"] = float(score_v)
                except Exception:
                    pass

            px = price_resolver(day, code6, ts_unix=ts_unix, ts_str=ts_clean, reason=reason_s)
            eid = f"sm:{row_id}"
            if px > 0.0:
                price_updates.append((px, eid))

            to_insert.append((
                eid,
                day,
                ts_unix,
                src_s,
                code6,
                str(name or "").strip(),
                f"{src_s}:{st_s}",
                st_s,
                tier,
                px,
                json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
            ))

        if not to_insert:
            return {"scanned": len(raw_rows), "inserted": 0, "updated": 0, "days": len(day_list)}

        inserted = 0
        updated = 0
        w_conn: Optional[sqlite3.Connection] = None
        try:
            w_conn = sqlite3.connect(str(self.db_path), timeout=3.0)
            before = w_conn.total_changes
            w_conn.executemany(
                """
                INSERT OR IGNORE INTO events
                (event_id, trade_date, ts, source, code, name, route_id, signal_kind, priority_tier, price, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                to_insert,
            )
            inserted = max(0, w_conn.total_changes - before)

            if price_updates:
                before_u = w_conn.total_changes
                w_conn.executemany(
                    "UPDATE events SET price = ? WHERE event_id = ? AND (price IS NULL OR price <= 0)",
                    price_updates,
                )
                updated += max(0, w_conn.total_changes - before_u)

            # 对同一时间窗内来自 Spool 或其他来源但缺少 price 的记录同步补全
            orphan_missing = w_conn.execute(
                """
                SELECT event_id, trade_date, ts, code, detail_json
                FROM events
                WHERE trade_date >= ? AND (price IS NULL OR price <= 0)
                """,
                (min_day,),
            ).fetchall()
            orphan_updates: List[Tuple[float, str]] = []
            for o_eid, o_day, o_ts, o_code, o_detail in orphan_missing:
                o_reason = ""
                if o_detail:
                    try:
                        parsed = json.loads(o_detail)
                        if isinstance(parsed, dict):
                            o_reason = str(parsed.get("reason") or "")
                    except Exception:
                        pass
                o_px = price_resolver(str(o_day or ""), str(o_code or ""), ts_unix=float(o_ts or 0.0), reason=o_reason)
                if o_px > 0.0:
                    orphan_updates.append((o_px, str(o_eid)))
            if orphan_updates:
                before_ou = w_conn.total_changes
                w_conn.executemany(
                    "UPDATE events SET price = ? WHERE event_id = ? AND (price IS NULL OR price <= 0)",
                    orphan_updates,
                )
                updated += max(0, w_conn.total_changes - before_ou)

            w_conn.commit()
        except Exception as exc:
            logger.debug("[UnifiedLedger] backfill write skipped: %s", exc)
        finally:
            if w_conn is not None:
                try:
                    w_conn.close()
                except Exception:
                    pass
        return {"scanned": len(raw_rows), "inserted": inserted, "updated": updated, "days": len(day_list)}

    def ensure_recent_events_synced(
        self,
        root_dir: Optional[str | Path] = None,
        lookback_days: int = 14,
        min_interval_sec: float = 15.0,
    ) -> Dict[str, int]:
        """自动定位同根目录下 signal_strategy.db 并将最近 N 天实时信号同步至 events（带节流保护）。"""
        now_v = time.time()
        with self._lock:
            if (now_v - self._last_sync_ts) < max(0.0, float(min_interval_sec)):
                return {"skipped": 1, "scanned": 0, "inserted": 0, "updated": 0}
            self._last_sync_ts = now_v

        ss_candidates: List[Path] = []
        if root_dir:
            ss_candidates.append(Path(root_dir) / "signal_strategy.db")
        # 默认 db_path 位于 <root>/logs/signal_tracking/unified_ledger.db
        if self.db_path.parent.name == "signal_tracking" and self.db_path.parent.parent.name == "logs":
            ss_candidates.append(self.db_path.parent.parent.parent / "signal_strategy.db")
        if not _is_pytest():
            try:
                from sys_utils import get_app_root
                ss_candidates.append(Path(get_app_root()) / "signal_strategy.db")
            except Exception:
                pass

        for cand in ss_candidates:
            if cand.is_file():
                ts_cand = self._resolve_sibling_trading_db(ss_path=cand)
                res = self.backfill_events_from_signal_db(
                    cand,
                    lookback_days=lookback_days,
                    trading_signals_db=ts_cand,
                )
                res["skipped"] = 0
                return res
        return {"skipped": 0, "scanned": 0, "inserted": 0, "updated": 0}

    def query_available_dates(self, limit: int = 14) -> List[str]:
        """只读返回 events 表中有记录的最近交易日列表（降序）。"""
        if not self.db_path.is_file():
            return []
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1.0)
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM events WHERE trade_date != '' ORDER BY trade_date DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [str(r[0]) for r in rows if r and r[0]]
        except Exception:
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def query_primary_stock_cards(
        self,
        trade_date: Optional[str] = None,
        limit: int = 100,
        tier_filter: Optional[str] = None,
        auto_ingest: bool = False,
        route_filter: Optional[str] = None,
        fallback_recent_days: int = 14,
    ) -> Dict[str, Any]:
        """只读聚合当日事件为「一票一主卡 + 共振标签」，支持按红黑榜 route_id 联动过滤与近14日回退。"""
        if auto_ingest:
            self.ingest_spools_throttled()

        day = str(trade_date or "").strip()
        rfilter = str(route_filter or "").strip()
        scope = "day"
        ev_rows: List[Tuple[Any, ...]] = []
        conn: Optional[sqlite3.Connection] = None
        try:
            if not self.db_path.is_file():
                return {
                    "trade_date": day or time.strftime("%Y-%m-%d"),
                    "total_events": 0,
                    "total_stocks": 0,
                    "route_filter": rfilter,
                    "scope": scope,
                    "cards": [],
                }
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1.0)
            if not day:
                row = conn.execute("SELECT MAX(trade_date) FROM events").fetchone()
                day = str((row[0] if row and row[0] else "") or time.strftime("%Y-%m-%d"))

            if rfilter:
                ev_rows = conn.execute(
                    """
                    SELECT event_id, ts, source, code, name, route_id, signal_kind, priority_tier, price, detail_json, trade_date
                    FROM events
                    WHERE trade_date = ? AND route_id = ?
                    ORDER BY ts ASC
                    """,
                    (day, rfilter),
                ).fetchall()
                if not ev_rows and int(fallback_recent_days) > 0:
                    min_day_rows = conn.execute(
                        "SELECT DISTINCT trade_date FROM events WHERE trade_date != '' ORDER BY trade_date DESC LIMIT ?",
                        (max(1, int(fallback_recent_days)),),
                    ).fetchall()
                    if min_day_rows:
                        cutoff_d = min(str(x[0]) for x in min_day_rows if x and x[0])
                        ev_rows = conn.execute(
                            """
                            SELECT event_id, ts, source, code, name, route_id, signal_kind, priority_tier, price, detail_json, trade_date
                            FROM events
                            WHERE trade_date >= ? AND route_id = ?
                            ORDER BY ts ASC
                            """,
                            (cutoff_d, rfilter),
                        ).fetchall()
                        if ev_rows:
                            scope = f"recent_{len(min_day_rows)}d"
            else:
                ev_rows = conn.execute(
                    """
                    SELECT event_id, ts, source, code, name, route_id, signal_kind, priority_tier, price, detail_json, trade_date
                    FROM events
                    WHERE trade_date = ?
                    ORDER BY ts ASC
                    """,
                    (day,),
                ).fetchall()
        except Exception as exc:
            logger.debug("[UnifiedLedger] query_primary_stock_cards skipped: %s", exc)
            return {
                "trade_date": day or time.strftime("%Y-%m-%d"),
                "total_events": 0,
                "total_stocks": 0,
                "route_filter": rfilter,
                "scope": scope,
                "cards": [],
            }
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        tier_rank_map = {"P0_PROTECT": 3, "P1_ACTION": 2, "P2_WATCH": 1}
        grouped: Dict[str, Dict[str, Any]] = {}
        for _eid, ts_v, src, raw_code, raw_name, route_id, sig_kind, tier, price_v, detail_raw, ev_day in ev_rows:
            code = str(raw_code or "").strip().zfill(6)
            if not code:
                continue
            tier_s = str(tier or "P2_WATCH").strip()
            trank = tier_rank_map.get(tier_s, 1)
            ts_f = float(ts_v or 0.0)
            detail: Dict[str, Any] = {}
            if detail_raw:
                try:
                    parsed = json.loads(detail_raw)
                    if isinstance(parsed, dict):
                        detail = parsed
                except Exception:
                    detail = {}

            badge = str(sig_kind or route_id or "").strip()
            src_s = str(src or "").strip()
            summary = str(
                detail.get("reason")
                or detail.get("tier_reason")
                or detail.get("action")
                or route_id
                or badge
            ).strip()

            ent = grouped.get(code)
            if ent is None:
                grouped[code] = {
                    "code": code,
                    "name": str(raw_name or code),
                    "priority_tier": tier_s,
                    "tier_rank": trank,
                    "primary_signal": badge or str(route_id or ""),
                    "route_id": str(route_id or ""),
                    "last_ts": ts_f,
                    "trade_date": str(ev_day or day),
                    "price": float(price_v or 0.0),
                    "confluence_badges": [badge] if badge else [],
                    "sources": [src_s] if src_s else [],
                    "event_count": 1,
                    "summary": summary,
                }
            else:
                ent["event_count"] += 1
                if raw_name and ent["name"] == code:
                    ent["name"] = str(raw_name)
                if badge and badge not in ent["confluence_badges"] and len(ent["confluence_badges"]) < 8:
                    ent["confluence_badges"].append(badge)
                if src_s and src_s not in ent["sources"]:
                    ent["sources"].append(src_s)
                px_f = float(price_v or 0.0)
                if px_f > 0.0 and (ent["price"] <= 0.0 or ts_f >= ent["last_ts"]):
                    ent["price"] = px_f
                if (trank, ts_f) >= (ent["tier_rank"], ent["last_ts"]):
                    ent["priority_tier"] = tier_s
                    ent["tier_rank"] = trank
                    ent["primary_signal"] = badge or str(route_id or ent["primary_signal"])
                    ent["route_id"] = str(route_id or ent["route_id"])
                    ent["last_ts"] = ts_f
                    ent["trade_date"] = str(ev_day or day)
                    if summary:
                        ent["summary"] = summary

        cards = list(grouped.values())
        tf = str(tier_filter or "").strip().upper()
        if tf == "P0_P1":
            cards = [c for c in cards if c["priority_tier"] in ("P0_PROTECT", "P1_ACTION")]
        elif tf == "P1_ONLY":
            cards = [c for c in cards if c["priority_tier"] == "P1_ACTION"]

        cards.sort(key=lambda c: (-c["tier_rank"], -len(c["confluence_badges"]), -c["last_ts"], c["code"]))
        if limit > 0:
            cards = cards[: int(limit)]

        for c in cards:
            if c["last_ts"] > 0:
                fmt = "%m-%d %H:%M" if scope != "day" else "%H:%M:%S"
                c["time_str"] = time.strftime(fmt, time.localtime(c["last_ts"]))
            else:
                c["time_str"] = c.get("trade_date") or "--:--:--"

        return {
            "trade_date": day,
            "total_events": len(ev_rows),
            "total_stocks": len(grouped),
            "route_filter": rfilter,
            "scope": scope,
            "cards": cards,
        }

    def query_route_scorecard(self, limit: int = 50) -> List[Dict[str, Any]]:
        """只读返回实证红黑榜记分卡，按建议分级(P0>P1>P2)与 T+1 平均收益降序排列。"""
        try:
            if not self.db_path.is_file():
                return []
            with sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1.0) as conn:
                rows = conn.execute(
                    """
                    SELECT route_id, window_days, sample_count, win_rate, avg_t1_high_pct,
                           avg_t1_close_pct, avg_t3_close_pct, profit_factor, recommended_tier, updated_at
                    FROM route_scorecard
                    """
                ).fetchall()
        except Exception as exc:
            logger.debug("[UnifiedLedger] query_route_scorecard skipped: %s", exc)
            return []

        tier_rank_map = {"P0_PROTECT": 3, "P1_ACTION": 2, "P2_WATCH": 1}
        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append({
                "route_id": str(r[0] or ""),
                "window_days": int(r[1] or 0),
                "sample_count": int(r[2] or 0),
                "win_rate": float(r[3] or 0.0),
                "avg_t1_high_pct": float(r[4] or 0.0),
                "avg_t1_close_pct": float(r[5] or 0.0),
                "avg_t3_close_pct": float(r[6]) if r[6] is not None else None,
                "profit_factor": float(r[7] or 0.0),
                "recommended_tier": str(r[8] or "P2_WATCH"),
                "updated_at": str(r[9] or ""),
            })
        out.sort(
            key=lambda x: (
                -tier_rank_map.get(x["recommended_tier"], 0),
                -(x["avg_t1_close_pct"] or 0.0),
                -(x["win_rate"] or 0.0),
            )
        )
        return out[: int(limit)] if limit > 0 else out

    def refresh_route_scorecard_from_signal_db(
        self,
        signal_strategy_db: str | Path,
        minute_cache_root: str | Path,
        *,
        lookback_days: int = 14,
        min_samples: int = 10,
    ) -> List[Dict[str, Any]]:
        """只读扫描 signal_strategy.db 与本地分钟缓存，生成近 N 日信号源红黑榜记分卡。"""
        ss_path = Path(signal_strategy_db)
        if not ss_path.is_file():
            return []

        from ats.fusion.replay import DayReplay, ReplayConfig
        rp = DayReplay(config=ReplayConfig(
            top_n=10,
            step=5,
            persist_context=False,
            market_path=os.devnull,
            use_production_history=False,
            history_root=str(minute_cache_root),
        ))
        if not rp.cache:
            return []

        day_ohlc: Dict[str, Tuple[List[str], Dict[str, Tuple[float, float]]]] = {}
        all_days: set[str] = set()
        for raw_code, arr in rp.cache.items():
            if arr is None or len(arr) == 0:
                continue
            code = str(raw_code).zfill(6)
            dm: Dict[str, Tuple[float, float]] = {}
            for ts_v, hi_v, cl_v in zip(arr["time"].astype("int64"), arr["high"], arr["close"]):
                if cl_v <= 0 or hi_v <= 0:
                    continue
                ds = time.strftime("%Y-%m-%d", time.localtime(int(ts_v)))
                all_days.add(ds)
                prev = dm.get(ds)
                if prev is None:
                    dm[ds] = (float(hi_v), float(cl_v))
                else:
                    dm[ds] = (max(prev[0], float(hi_v)), float(cl_v))
            if dm:
                day_ohlc[code] = (sorted(dm.keys()), dm)

        sorted_days = sorted(all_days)
        if len(sorted_days) < 2:
            return []
        start_day = sorted_days[max(0, len(sorted_days) - max(2, int(lookback_days)))]
        end_day = sorted_days[-1]

        with sqlite3.connect(f"file:{ss_path}?mode=ro", uri=True, timeout=5.0) as conn:
            sig_rows = conn.execute(
                """
                SELECT substr(timestamp, 1, 10) AS d, code, signal_type, source
                FROM signal_message
                WHERE timestamp >= ? AND timestamp < ?
                GROUP BY d, code, signal_type, source
                """,
                (start_day, end_day),
            ).fetchall()

        buckets: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"n": 0, "wins": 0, "t1_hi": [], "t1_cl": [], "t3_cl": []}
        )
        for d, code, stype, src in sig_rows:
            c = str(code or "").strip().zfill(6)
            ent = day_ohlc.get(c)
            if not ent or d not in ent[1]:
                continue
            days_s, dm = ent
            idx = days_s.index(d)
            if idx + 1 >= len(days_s):
                continue
            p0 = dm[d][1]
            if p0 <= 0:
                continue
            t1_h, t1_c = dm[days_s[idx + 1]]
            r_hi = (t1_h / p0 - 1.0) * 100.0
            r_cl = (t1_c / p0 - 1.0) * 100.0
            r_t3 = ((dm[days_s[idx + 3]][1] / p0 - 1.0) * 100.0) if (idx + 3 < len(days_s)) else None

            route_id = f"{src}:{stype}"
            b = buckets[route_id]
            b["n"] += 1
            if r_cl >= 0.15 or (r_hi >= 2.0 and r_cl > -1.0):
                b["wins"] += 1
            b["t1_hi"].append(r_hi)
            b["t1_cl"].append(r_cl)
            if r_t3 is not None:
                b["t3_cl"].append(r_t3)

        now_iso = datetime.now().isoformat(timespec="seconds")
        cards: List[Dict[str, Any]] = []
        db_rows: List[Tuple[Any, ...]] = []
        for route_id, b in buckets.items():
            n = b["n"]
            if n < int(min_samples):
                continue
            wr = round(b["wins"] / n, 4)
            avg_hi = round(sum(b["t1_hi"]) / n, 2)
            avg_cl = round(sum(b["t1_cl"]) / n, 2)
            avg_t3 = round(sum(b["t3_cl"]) / len(b["t3_cl"]), 2) if b["t3_cl"] else None
            pos = [x for x in b["t1_cl"] if x > 0]
            neg = [x for x in b["t1_cl"] if x < 0]
            pf = round((sum(pos) / len(pos)) / abs(sum(neg) / len(neg)), 2) if (pos and neg) else 0.0
            stype_only = route_id.split(":", 1)[-1]
            if stype_only in P0_PROTECT_KINDS:
                rec_tier = "P0_PROTECT"
            elif avg_cl >= 0.0 and (avg_t3 is None or avg_t3 >= 0.5) and wr >= 0.48:
                rec_tier = "P1_ACTION"
            else:
                rec_tier = "P2_WATCH"
            card = {
                "route_id": route_id,
                "window_days": len(sorted_days),
                "sample_count": n,
                "win_rate": wr,
                "avg_t1_high_pct": avg_hi,
                "avg_t1_close_pct": avg_cl,
                "avg_t3_close_pct": avg_t3,
                "profit_factor": pf,
                "recommended_tier": rec_tier,
                "updated_at": now_iso,
            }
            cards.append(card)
            db_rows.append((
                route_id, len(sorted_days), n, wr, avg_hi, avg_cl, avg_t3, pf, rec_tier, now_iso
            ))

        cards.sort(key=lambda x: (x["avg_t1_close_pct"], x["win_rate"]), reverse=True)
        if db_rows:
            with sqlite3.connect(str(self.db_path), timeout=5.0) as conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO route_scorecard
                    (route_id, window_days, sample_count, win_rate, avg_t1_high_pct, avg_t1_close_pct,
                     avg_t3_close_pct, profit_factor, recommended_tier, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    db_rows,
                )
                conn.commit()
        return cards

    def query_alert_broadcasts(
        self,
        trade_date: Optional[str] = None,
        limit: int = 300,
        source_filter: Optional[str] = None,
        only_delivered: bool = False,
        only_buyable: bool = False,
        tier_filter: Optional[str] = None,
        search_text: str = "",
    ) -> List[Dict[str, Any]]:
        """只读查询全系统报警回放记录（按时间倒序）。"""
        if not self.db_path.is_file():
            return []
        clauses: List[str] = []
        params: List[Any] = []
        if trade_date:
            clauses.append("trade_date = ?")
            params.append(str(trade_date).strip()[:10])
        if source_filter and source_filter not in ("ALL", "全部"):
            clauses.append("source LIKE ?")
            params.append(f"%{source_filter.strip()}%")
        if only_delivered:
            clauses.append("delivery_status = 'DELIVERED'")
        if only_buyable:
            clauses.append("buyable_status = '可买'")
        if tier_filter and str(tier_filter).upper() == "P0_P1":
            clauses.append("priority_tier IN ('P0_PROTECT', 'P1_ACTION')")
        elif tier_filter and str(tier_filter).upper() == "P1_ONLY":
            clauses.append("priority_tier = 'P1_ACTION'")
        if search_text and search_text.strip():
            kw = f"%{search_text.strip()}%"
            clauses.append("(code LIKE ? OR name LIKE ? OR reason LIKE ? OR voice_text LIKE ?)")
            params.extend([kw, kw, kw, kw])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT alert_id, trade_date, ts, owner, source, code, name, priority_tier, priority_rank,
                   score, trigger_price, trigger_pct, buyable_status, market_regime, delivery_status,
                   title, reason, voice_text, detail_json
            FROM alert_broadcasts
            {where_sql}
            ORDER BY ts DESC
            LIMIT ?
        """
        params.append(max(1, int(limit)))
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1.5)
            rows = conn.execute(sql, params).fetchall()
        except Exception as exc:
            logger.debug("[UnifiedLedger] query_alert_broadcasts skipped: %s", exc)
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        out: List[Dict[str, Any]] = []
        for r in rows:
            ts_f = float(r[2] or 0.0)
            out.append({
                "alert_id": str(r[0] or ""),
                "trade_date": str(r[1] or ""),
                "ts": ts_f,
                "time_str": time.strftime("%H:%M:%S", time.localtime(ts_f)) if ts_f > 0 else "--:--:--",
                "owner": str(r[3] or ""),
                "source": str(r[4] or ""),
                "code": str(r[5] or ""),
                "name": str(r[6] or ""),
                "priority_tier": str(r[7] or "P2_WATCH"),
                "priority_rank": int(r[8] or 3),
                "score": float(r[9] or 0.0),
                "trigger_price": float(r[10] or 0.0),
                "trigger_pct": float(r[11] or 0.0),
                "buyable_status": str(r[12] or ""),
                "market_regime": str(r[13] or ""),
                "delivery_status": str(r[14] or ""),
                "title": str(r[15] or ""),
                "reason": str(r[16] or ""),
                "voice_text": str(r[17] or ""),
            })
        return out

    def settle_outcomes_from_minute_cache(
        self,
        minute_cache_path: Optional[str | Path] = None,
        *,
        signal_strategy_db: Optional[str | Path] = None,
        lookback_days: int = 14,
        min_samples: int = 5,
    ) -> Dict[str, Any]:
        """使用兼容 Zstd/Pickle 的分钟 K 线缓存结算 events 中历史 PENDING 记录并刷新 route_scorecard。"""
        from ats.market_regime_and_trap_evaluator import load_minute_cache_daily_ohlc

        sorted_days, day_ohlc = load_minute_cache_daily_ohlc(minute_cache_path)
        if len(sorted_days) < 2 or not day_ohlc:
            return {"settled": 0, "scorecard_count": 0, "skipped": "minute_cache_unavailable"}

        latest_day = sorted_days[-1]
        now_iso = datetime.now().isoformat(timespec="seconds")

        settled_updates: List[Tuple[Any, ...]] = []
        outcome_rows: List[Tuple[Any, ...]] = []
        buckets: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {"n": 0, "wins": 0, "t1_hi": [], "t1_cl": [], "t3_cl": []}
        )

        with sqlite3.connect(str(self.db_path), timeout=5.0) as conn:
            pending_rows = conn.execute(
                """
                SELECT event_id, trade_date, code, route_id, price
                FROM events
                WHERE trade_date < ? AND (settled_status IS NULL OR settled_status != 'SETTLED')
                """,
                (latest_day,),
            ).fetchall()

            for eid, d, raw_code, rid, trig_px in pending_rows:
                code = str(raw_code or "").strip().zfill(6)
                ent = day_ohlc.get(code)
                if ent is None or d not in ent[1]:
                    continue
                ds_list, dm = ent
                idx = ds_list.index(d)
                if idx + 1 >= len(ds_list):
                    continue
                o0, h0, l0, c0 = dm[d]
                p0 = float(trig_px or 0.0) if float(trig_px or 0.0) > 0.0 else c0
                if p0 <= 0.0:
                    continue
                o1, h1, l1, c1 = dm[ds_list[idx + 1]]
                t0_cl = round((c0 / p0 - 1.0) * 100.0, 2)
                t1_o = round((o1 / c0 - 1.0) * 100.0, 2) if c0 > 0 else 0.0
                t1_h = round((h1 / p0 - 1.0) * 100.0, 2)
                t1_c = round((c1 / p0 - 1.0) * 100.0, 2)
                t3_c = round((dm[ds_list[idx + 3]][3] / p0 - 1.0) * 100.0, 2) if (idx + 3 < len(ds_list)) else None
                mfe = round((max(h0, h1) / p0 - 1.0) * 100.0, 2)
                mae = round((min(l0, l1) / p0 - 1.0) * 100.0, 2)
                is_gd = 1 if t1_o < -0.5 else 0
                is_k3 = 1 if t1_c <= -3.0 else 0
                is_trap = 1 if ((t1_o >= 0.5 or t1_h >= 2.0) and t1_c <= -1.0) else 0

                settled_updates.append((t1_c, t3_c, "SETTLED", eid))
                outcome_rows.append((
                    eid, d, code, str(rid or ""), p0, "", "",
                    None, None, None, t0_cl, t1_o, t1_h, t1_c, t3_c,
                    mfe, mae, is_gd, is_k3, is_trap, now_iso,
                ))

            if settled_updates:
                conn.executemany(
                    "UPDATE events SET t1_close_pnl_pct = ?, t3_close_pnl_pct = ?, settled_status = ? WHERE event_id = ?",
                    settled_updates,
                )
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO signal_outcomes
                    (event_id, trade_date, code, route_id, trigger_price, buyable_status, market_regime,
                     ret_5m, ret_15m, ret_30m, t0_close_pct, t1_open_pct, t1_high_pct, t1_close_pct,
                     t3_close_pct, mfe_pct, mae_pct, is_gap_down, is_kill3, is_bull_trap, settled_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    outcome_rows,
                )
                conn.commit()

            # 汇总近 lookback_days 日已结算 signal_outcomes 刷新 route_scorecard
            start_day = sorted_days[max(0, len(sorted_days) - max(2, int(lookback_days)))]
            ev_settled = conn.execute(
                """
                SELECT trade_date, code, route_id, MAX(t1_high_pct), AVG(t1_close_pct), AVG(t3_close_pct)
                FROM signal_outcomes
                WHERE trade_date >= ? AND route_id != ''
                GROUP BY trade_date, code, route_id
                """,
                (start_day,),
            ).fetchall()
            for _d, _c, rid, r_hi, r_cl, r_t3 in ev_settled:
                b = buckets[str(rid)]
                b["n"] += 1
                if (r_cl is not None and float(r_cl) >= 0.15) or (r_hi is not None and float(r_hi) >= 2.0 and (r_cl or 0.0) > -1.0):
                    b["wins"] += 1
                if r_hi is not None:
                    b["t1_hi"].append(float(r_hi))
                if r_cl is not None:
                    b["t1_cl"].append(float(r_cl))
                if r_t3 is not None:
                    b["t3_cl"].append(float(r_t3))

        # 若提供 signal_strategy.db，则补充统计其中已发生信号
        if signal_strategy_db and Path(signal_strategy_db).is_file():
            try:
                start_day = sorted_days[max(0, len(sorted_days) - max(2, int(lookback_days)))]
                with sqlite3.connect(f"file:{signal_strategy_db}?mode=ro", uri=True, timeout=3.0) as sconn:
                    srows = sconn.execute(
                        """
                        SELECT created_date, code, signal_type, source
                        FROM signal_message
                        WHERE created_date >= ? AND created_date < ?
                        GROUP BY created_date, code, signal_type, source
                        """,
                        (start_day, latest_day),
                    ).fetchall()
                for d, code, stype, src in srows:
                    c = str(code or "").strip().zfill(6)
                    ent = day_ohlc.get(c)
                    if ent is None or d not in ent[1]:
                        continue
                    ds_list, dm = ent
                    idx = ds_list.index(d)
                    if idx + 1 >= len(ds_list):
                        continue
                    c0 = dm[d][3]
                    if c0 <= 0.0:
                        continue
                    _, h1, _, c1 = dm[ds_list[idx + 1]]
                    r_hi = (h1 / c0 - 1.0) * 100.0
                    r_cl = (c1 / c0 - 1.0) * 100.0
                    r_t3 = ((dm[ds_list[idx + 3]][3] / c0 - 1.0) * 100.0) if (idx + 3 < len(ds_list)) else None
                    rid = f"{src or 'live_strategy'}:{stype}"
                    if rid in buckets and buckets[rid]["n"] > 0:
                        continue
                    b = buckets[rid]
                    b["n"] += 1
                    if r_cl >= 0.15 or (r_hi >= 2.0 and r_cl > -1.0):
                        b["wins"] += 1
                    b["t1_hi"].append(r_hi)
                    b["t1_cl"].append(r_cl)
                    if r_t3 is not None:
                        b["t3_cl"].append(r_t3)
            except Exception as exc:
                logger.debug("[UnifiedLedger] signal_strategy scorecard merge skipped: %s", exc)

        db_rows: List[Tuple[Any, ...]] = []
        for rid, b in buckets.items():
            n = int(b["n"])
            if n < int(min_samples) or not b["t1_cl"]:
                continue
            wr = round(b["wins"] / n, 4)
            avg_hi = round(sum(b["t1_hi"]) / len(b["t1_hi"]), 2) if b["t1_hi"] else 0.0
            avg_cl = round(sum(b["t1_cl"]) / len(b["t1_cl"]), 2)
            avg_t3 = round(sum(b["t3_cl"]) / len(b["t3_cl"]), 2) if b["t3_cl"] else None
            pos = [x for x in b["t1_cl"] if x > 0]
            neg = [x for x in b["t1_cl"] if x < 0]
            pf = round((sum(pos) / len(pos)) / abs(sum(neg) / len(neg)), 2) if (pos and neg) else 0.0
            stype_only = rid.split(":", 1)[-1]
            if stype_only in P0_PROTECT_KINDS:
                rec_tier = "P0_PROTECT"
            elif avg_cl >= 0.2 and wr >= 0.45:
                rec_tier = "P1_ACTION"
            else:
                rec_tier = "P2_WATCH"
            db_rows.append((rid, len(sorted_days), n, wr, avg_hi, avg_cl, avg_t3, pf, rec_tier, now_iso))

        if db_rows:
            with sqlite3.connect(str(self.db_path), timeout=5.0) as conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO route_scorecard
                    (route_id, window_days, sample_count, win_rate, avg_t1_high_pct, avg_t1_close_pct,
                     avg_t3_close_pct, profit_factor, recommended_tier, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    db_rows,
                )
                conn.commit()
        return {"settled": len(settled_updates), "scorecard_count": len(db_rows)}

    def _has_unsettled_prior_events(self, today_s: str) -> bool:
        """只读检测是否存在历史交易日未结算的 PENDING 事件。"""
        if not self.db_path.is_file():
            return False
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1.0)
            row = conn.execute(
                """
                SELECT 1 FROM events
                WHERE trade_date < ? AND (settled_status IS NULL OR settled_status != 'SETTLED')
                LIMIT 1
                """,
                (str(today_s)[:10],),
            ).fetchone()
            return row is not None
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _scorecard_needs_refresh(self, today_s: str) -> bool:
        """只读检测 route_scorecard 是否为空或落后于今日（且 events 已有历史记录）。"""
        if not self.db_path.is_file():
            return False
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1.0)
            has_hist = conn.execute(
                "SELECT 1 FROM events WHERE trade_date < ? LIMIT 1",
                (str(today_s)[:10],),
            ).fetchone()
            if has_hist is None:
                return False
            row = conn.execute("SELECT MAX(updated_at) FROM route_scorecard").fetchone()
            last_upd = str((row[0] if row and row[0] else "") or "")[:10]
            return not last_upd or last_upd < str(today_s)[:10]
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def run_periodic_maintenance(
        self,
        minute_cache_path: Optional[str | Path] = None,
        signal_strategy_db: Optional[str | Path] = None,
        now_ts: Optional[float] = None,
        max_files: int = 200,
        force: bool = False,
    ) -> Dict[str, Any]:
        """后台周期维护：非交易期零待办时绝对零 SQLite 写入；跨进程租约防冲突；启动/收盘自动补结算。"""
        now_v = float(now_ts if now_ts is not None else time.time())
        lt = time.localtime(now_v)
        today_s = time.strftime("%Y-%m-%d", lt)
        hhmm = lt.tm_hour * 100 + lt.tm_min
        is_trade_day = _is_trading_day(today_s)
        need_eod = is_trade_day and hhmm >= 1506 and self._last_settled_day != today_s
        need_startup = not self._startup_catchup_done

        if not force and not need_startup and not need_eod:
            dirty_events, dirty_alerts, _ = self._scan_dirty_spools(max_files=1, only_changed=True)
            is_active = _is_active_ledger_window(now_v)
            has_prunable = self._has_prunable_ingested_spools(now_v) if is_active else False
            if not dirty_events and not dirty_alerts and not has_prunable:
                reason = "idle_clean" if is_active else "idle_offhours"
                return {"skipped": reason, "ingest": None, "settled": None}

        if not self.claim_alert(
            "000000",
            "sys:ledger_maint",
            channel="maint",
            owner=f"pid:{os.getpid()}",
            priority_tier="P2_WATCH",
            ttl_sec=25.0,
            now_ts=now_v,
        ):
            return {"skipped": "lease_held", "ingest": None, "settled": None}

        res: Dict[str, Any] = {
            "skipped": None,
            "ingest": self.ingest_spools_throttled(min_interval_sec=25.0, max_files=max_files, now_ts=now_v),
            "settled": None,
        }
        need_catchup = need_startup and (
            self._has_unsettled_prior_events(today_s) or self._scorecard_needs_refresh(today_s)
        )
        if need_eod or need_catchup:
            try:
                ss_db = signal_strategy_db
                if ss_db is None and not _is_pytest():
                    from sys_utils import get_app_root
                    cand = Path(get_app_root()) / "signal_strategy.db"
                    if cand.is_file():
                        ss_db = cand
                res["settled"] = self.settle_outcomes_from_minute_cache(
                    minute_cache_path=minute_cache_path,
                    signal_strategy_db=ss_db,
                )
            except Exception as exc:
                logger.debug("[UnifiedLedger] periodic settlement skipped: %s", exc)
            finally:
                try:
                    mod = sys.modules.get("ats.market_regime_and_trap_evaluator")
                    if mod is not None and hasattr(mod, "clear_minute_ohlc_cache"):
                        mod.clear_minute_ohlc_cache()
                except Exception:
                    pass
            try:
                res["archived_spools"] = self.compress_historical_spools(
                    keep_raw_days=1,
                    zstd_level=6,
                    now_ts=now_v,
                )
            except Exception as exc:
                logger.debug("[UnifiedLedger] compress_historical_spools skipped: %s", exc)
            if need_eod:
                self._last_settled_day = today_s
                self._last_eod_checked_day = today_s
        if not self._startup_catchup_done:
            self._startup_catchup_done = True
        return res


_SINGLETON_LOCK = threading.Lock()
_SINGLETON: Optional[UnifiedSignalLedger] = None


def get_unified_ledger(db_path: Optional[str | Path] = None) -> UnifiedSignalLedger:
    """获取默认全局单例（传入自定义 db_path 时返回独立实例）。"""
    if db_path is not None:
        return UnifiedSignalLedger(db_path=db_path)
    global _SINGLETON
    if _SINGLETON is None:
        with _SINGLETON_LOCK:
            if _SINGLETON is None:
                _SINGLETON = UnifiedSignalLedger()
    return _SINGLETON


def start_ledger_maintenance_daemon(
    stop_event: threading.Event,
    interval_sec: float = 60.0,
    initial_delay_sec: float = 3.0,
) -> Optional[threading.Thread]:
    """启动统一台账后台自愈守护线程（非交易期 5 分钟真呼吸且零待办零写盘，pytest 下自动禁用）。"""
    if _is_pytest():
        return None

    def _loop() -> None:
        if stop_event.wait(max(0.0, float(initial_delay_sec))):
            return
        while not stop_event.is_set():
            try:
                ledger = get_unified_ledger()
                if ledger.has_pending_maintenance_work():
                    ledger.run_periodic_maintenance()
            except Exception as exc:
                logger.debug("[UnifiedLedger] daemon maintenance skipped: %s", exc)
            now_v = time.time()
            sleep_sec = (
                max(15.0, float(interval_sec))
                if _is_active_ledger_window(now_v)
                else max(300.0, float(interval_sec))
            )
            if stop_event.wait(sleep_sec):
                return

    t = threading.Thread(target=_loop, name="TKLedgerMaintenance", daemon=True)
    t.start()
    return t
