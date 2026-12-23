# -*- coding: utf-8 -*-
"""
ats/today_buyable_selector.py — 今日唯一可买精选清单汇聚器

聚合 4 源候选并执行生态门禁、动态诱多杀跌率过滤与未封板可买度检验：
1. CatcherAlignmentEngine.build_today_actionable_opportunities(only_buyable=False)
2. UnifiedSignalLedger.query_primary_stock_cards(tier_filter="P1_ONLY")
3. HotPool 强形态（若传入/可读）
4. datacsv/next_day_anomaly_watch_{day}.json.gz（只读）

冰点/诱多主杀红灯日允许返回 allowed_count = 0，明确给出空仓防御提示，绝不硬凑买点。
"""

from __future__ import annotations

import gzip
import json
import logging
import math
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("ats.today_buyable_selector")

_INDEX_CODES = frozenset({"999999", "000001", "399001", "399006", "399005", "000300", "000688"})


def _norm_code6(raw: Any) -> str:
    s = str(raw or "").strip().split(".")[0]
    low = s.lower()
    if len(low) >= 8 and low[:2] in ("sh", "sz", "bj") and low[2:].isdigit():
        return low[2:].zfill(6)
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits.zfill(6) if digits else ""


def _limit_pct_for_code(code: str) -> float:
    c = _norm_code6(code)
    if c.startswith(("300", "301", "688", "689")):
        return 20.0
    if c.startswith(("43", "83", "87", "92")):
        return 30.0
    return 10.0


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else default
    except (TypeError, ValueError):
        return default


def _resolve_root(root_dir: Optional[str | Path] = None) -> Path:
    if root_dir:
        return Path(root_dir)
    try:
        from sys_utils import get_app_root
        return Path(get_app_root())
    except Exception:
        return Path(os.path.dirname(os.path.abspath(sys.executable)))


def _extract_quote_map(live_df: Any, codes: Set[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if live_df is None or getattr(live_df, "empty", True) or not codes:
        return out
    try:
        idx = live_df.index
        cols = list(getattr(live_df, "columns", ()))
        code_lookup = None
        missing = [c for c in codes if c not in idx]
        if missing and "code" in cols:
            col_s = live_df["code"].astype(str).str.strip().str.zfill(6)
            sub = live_df.loc[col_s.isin(missing)]
            if not getattr(sub, "empty", True):
                code_lookup = {}
                for i in range(len(sub)):
                    r_obj = sub.iloc[i]
                    rc = _norm_code6(r_obj.get("code", ""))
                    if rc and rc not in code_lookup:
                        code_lookup[rc] = r_obj
        for c in codes:
            row = None
            if c in idx:
                row = live_df.loc[c]
                if hasattr(row, "iloc") and getattr(row, "ndim", 1) > 1:
                    row = row.iloc[0]
            elif code_lookup and c in code_lookup:
                row = code_lookup[c]
            if row is None:
                continue

            def _g(keys: Tuple[str, ...]) -> float:
                for k in keys:
                    if k in row:
                        fv = _safe_float(row.get(k), 0.0)
                        if fv != 0.0:
                            return fv
                return 0.0

            out[c] = {
                "name": str(row.get("name", "") if hasattr(row, "get") else "").strip(),
                "price": _g(("trade", "price", "close", "now")),
                "day_pct": _g(("percent", "pct", "change_pct", "chg", "day_pct")),
                "vwap": _g(("vwap", "nclose", "twap")),
                "prev_close": _g(("llastp", "prev_close", "last_close")),
            }
    except Exception:
        return out
    return out


def _infer_buy_style(sig_tag: str, opp_type: str, day_pct: float, vwap_bias: float) -> str:
    txt = f"{sig_tag} {opp_type}"
    if "TAIL_LURKING" in txt or "尾盘潜伏" in txt:
        return "尾盘潜伏"
    if "AUCTION_SNIPER" in txt or "竞价狙击" in txt or "strong_auction" in txt:
        return "竞价狙击"
    if "承接低吸" in txt or "open_is_low" in txt or "OPEN_LOW" in txt or (day_pct <= 4.0 and abs(vwap_bias) <= 1.2):
        return "承接低吸"
    return "主线起爆"


def build_today_buyable_candidates(
    *,
    live_df: Any = None,
    regime_snapshot: Optional[Dict[str, Any]] = None,
    catcher_engine: Any = None,
    ledger: Any = None,
    root_dir: Optional[str | Path] = None,
    trade_date: Optional[str] = None,
    only_allowed: bool = True,
    only_buyable: bool = True,
    limit: int = 30,
) -> Dict[str, Any]:
    """汇聚全系统今日候选并按生态红黄绿灯 + 诱多率 + 可买度输出唯一精选清单。"""
    day = str(trade_date or (regime_snapshot or {}).get("trade_date") or datetime.now().strftime("%Y-%m-%d"))
    root = _resolve_root(root_dir)
    reg = regime_snapshot or {}
    regime_light = str(reg.get("regime_light") or "YELLOW_SELECTIVE")
    trap_routes: Set[str] = set(reg.get("trap_routes") or ())
    trap_types: Set[str] = set(reg.get("trap_signal_types") or ())

    merged: Dict[str, Dict[str, Any]] = {}

    def _add(
        code: str,
        name: str,
        source: str,
        sig_tag: str,
        *,
        trigger_price: float = 0.0,
        day_pct: float = 0.0,
        gradient: int = 0,
        score: float = 0.0,
        opp_type: str = "",
        support_price: float = 0.0,
        sector: str = "",
        route_id: str = "",
        reason: str = "",
    ) -> None:
        c = _norm_code6(code)
        if not c or len(c) != 6 or c in _INDEX_CODES:
            return
        ent = merged.get(c)
        if ent is None:
            merged[c] = {
                "code": c,
                "name": str(name or c),
                "sources": [source],
                "sig_tags": [sig_tag] if sig_tag else [],
                "route_ids": [route_id] if route_id else [],
                "trigger_price": float(trigger_price or 0.0),
                "day_pct": float(day_pct or 0.0),
                "gradient": int(gradient or 0),
                "score": float(score or 0.0),
                "opp_type": str(opp_type or ""),
                "support_price": float(support_price or 0.0),
                "sector": str(sector or ""),
                "reason": str(reason or ""),
            }
        else:
            if source not in ent["sources"]:
                ent["sources"].append(source)
            if sig_tag and sig_tag not in ent["sig_tags"]:
                ent["sig_tags"].append(sig_tag)
            if route_id and route_id not in ent["route_ids"]:
                ent["route_ids"].append(route_id)
            if name and (not ent["name"] or ent["name"] == c):
                ent["name"] = str(name)
            if trigger_price > 0.0 and ent["trigger_price"] <= 0.0:
                ent["trigger_price"] = float(trigger_price)
            if gradient > ent["gradient"]:
                ent["gradient"] = int(gradient)
            if score > ent["score"]:
                ent["score"] = float(score)
            if opp_type and not ent["opp_type"]:
                ent["opp_type"] = str(opp_type)
            if support_price > 0.0 and ent["support_price"] <= 0.0:
                ent["support_price"] = float(support_price)
            if sector and not ent["sector"]:
                ent["sector"] = str(sector)
            if reason and not ent["reason"]:
                ent["reason"] = str(reason)

    # 源 1: 潮汐捕手「今日机会」
    if catcher_engine is not None and hasattr(catcher_engine, "build_today_actionable_opportunities"):
        try:
            opp_res = catcher_engine.build_today_actionable_opportunities(day=day, only_buyable=False, limit=60)
            for row in (opp_res.get("rows") or ()):
                _add(
                    row.get("code", ""),
                    row.get("name", ""),
                    "潮汐捕手",
                    str(row.get("opp_type") or "机会"),
                    trigger_price=_safe_float(row.get("price") or row.get("trigger_price")),
                    day_pct=_safe_float(row.get("day_pct") or row.get("pct")),
                    gradient=int(row.get("gradient") or 0),
                    score=_safe_float(row.get("score") or row.get("opp_score")),
                    opp_type=str(row.get("opp_type") or ""),
                    support_price=_safe_float(row.get("support_price") or row.get("ref_support")),
                    sector=str(row.get("sector") or ""),
                    reason=str(row.get("reason") or row.get("summary") or ""),
                )
        except Exception as exc:
            logger.debug("[BuyableSelector] 潮汐机会读取跳过: %s", exc)

    # 源 2: 统一台账 P1 红榜主卡
    if ledger is not None and hasattr(ledger, "query_primary_stock_cards"):
        try:
            cards_res = ledger.query_primary_stock_cards(trade_date=day, tier_filter="P1_ONLY", limit=60)
            for c_row in (cards_res.get("cards") or ()):
                psig = str(c_row.get("primary_signal") or "")
                rid = str(c_row.get("route_id") or "")
                _add(
                    c_row.get("code", ""),
                    c_row.get("name", ""),
                    "统一台账红榜",
                    psig,
                    trigger_price=_safe_float(c_row.get("price")),
                    score=float(len(c_row.get("confluence_badges") or ())) * 20.0 + 50.0,
                    route_id=rid,
                    reason=str(c_row.get("summary") or psig),
                )
        except Exception as exc:
            logger.debug("[BuyableSelector] 统一台账读取跳过: %s", exc)

    # 源 3: 次日异动观察池 (datacsv/next_day_anomaly_watch_{day}.json.gz)
    nd_path = root / "datacsv" / f"next_day_anomaly_watch_{day}.json.gz"
    if nd_path.is_file():
        try:
            with gzip.open(nd_path, "rt", encoding="utf-8", errors="ignore") as f:
                nd_data = json.load(f)
            cands = nd_data.get("candidates", nd_data) if isinstance(nd_data, dict) else nd_data
            iter_items = cands.values() if isinstance(cands, dict) else (cands if isinstance(cands, list) else ())
            for item in iter_items:
                if not isinstance(item, dict):
                    continue
                _add(
                    item.get("code", ""),
                    item.get("name", ""),
                    "次日异动池",
                    str(item.get("strategy_id") or "次日异动"),
                    trigger_price=_safe_float(item.get("price") or item.get("ref_price")),
                    score=_safe_float(item.get("score"), 55.0),
                    reason=str(item.get("reason") or "次日异动观察候选"),
                )
        except Exception as exc:
            logger.debug("[BuyableSelector] 次日异动池读取跳过: %s", exc)

    # 关联实时行情
    quotes = _extract_quote_map(live_df, set(merged.keys()))

    rows_out: List[Dict[str, Any]] = []
    blocked_cnt = 0
    unbuyable_cnt = 0

    for code, ent in merged.items():
        q = quotes.get(code, {})
        curr_px = float(q.get("price") or 0.0)
        trig_px = float(ent["trigger_price"] or curr_px)
        if curr_px <= 0.0:
            curr_px = trig_px
        day_pct = float(q.get("day_pct") if q.get("day_pct") is not None else ent["day_pct"])
        if q.get("day_pct") == 0.0 and ent["day_pct"] != 0.0:
            day_pct = float(ent["day_pct"])
        vwap_px = float(q.get("vwap") or 0.0)
        name = q.get("name") or ent["name"] or code

        lim = _limit_pct_for_code(code)
        room = round(lim - day_pct, 2)
        if room <= 0.3:
            buyable_status = "已封板"
            unbuyable_cnt += 1
        elif room < 1.5:
            buyable_status = "冲板紧"
        else:
            buyable_status = "可买"

        vwap_bias = round((curr_px / vwap_px - 1.0) * 100.0, 2) if (curr_px > 0.0 and vwap_px > 0.0) else 0.0
        post_trig = round((curr_px / trig_px - 1.0) * 100.0, 2) if (curr_px > 0.0 and trig_px > 0.0) else 0.0
        sig_joined = " / ".join(ent["sig_tags"][:3])
        buy_style = _infer_buy_style(sig_joined, ent["opp_type"], day_pct, vwap_bias)
        invalid_px = round(ent["support_price"] if ent["support_price"] > 0 else (vwap_px * 0.995 if vwap_px > 0 else trig_px * 0.965), 2)

        # 门禁判定
        is_trap_route = any(rid in trap_routes for rid in ent["route_ids"]) or any(
            st in trap_types for st in ent["sig_tags"]
        )
        gate_status = "ALLOW"
        gate_reason = "通过生态与可买度检验"

        if is_trap_route and buy_style != "尾盘潜伏":
            gate_status = "BLOCKED_BY_REGIME"
            gate_reason = "近10日路线诱多/杀跌率过高"
            blocked_cnt += 1
        elif regime_light == "RED_DEFENSE":
            if buy_style == "尾盘潜伏":
                gate_status = "ALLOW"
                gate_reason = "主杀期防守型尾盘潜伏放行"
            elif buy_style == "承接低吸" and len(ent["sources"]) >= 2 and day_pct <= 4.0:
                gate_status = "ALLOW"
                gate_reason = "主杀期多源共振承接低吸放行"
            elif day_pct > 5.0 and vwap_bias > 2.0:
                gate_status = "BLOCKED_BY_REGIME"
                gate_reason = "主杀红灯禁止追高(>5%且偏离VWAP>2%)"
                blocked_cnt += 1
            elif ent["gradient"] >= 3 and len(ent["sources"]) >= 2 and room >= 2.0:
                gate_status = "WARN"
                gate_reason = "红灯期仅限强共振轻仓试错"
            else:
                gate_status = "BLOCKED_BY_REGIME"
                gate_reason = "主杀红灯拦截低确定性追涨"
                blocked_cnt += 1
        elif regime_light == "YELLOW_SELECTIVE" and day_pct > 7.0 and vwap_bias > 3.0:
            gate_status = "WARN"
            gate_reason = "偏离均线过高慎追"

        rows_out.append({
            "code": code,
            "name": name,
            "buy_style": buy_style,
            "buyable_status": buyable_status,
            "room_to_limit_pct": room,
            "trigger_price": round(trig_px, 2),
            "current_price": round(curr_px, 2),
            "day_pct": round(day_pct, 2),
            "vwap_bias_pct": vwap_bias,
            "post_trigger_pct": post_trig,
            "invalid_price": invalid_px,
            "gradient": ent["gradient"],
            "score": round(ent["score"], 1),
            "confluence_count": len(ent["sources"]),
            "sources": ent["sources"],
            "sector": ent["sector"],
            "sig_tag": sig_joined,
            "gate_status": gate_status,
            "gate_reason": gate_reason,
            "reason": ent["reason"],
        })

    _gate_ord = {"ALLOW": 0, "WARN": 1, "BLOCKED_BY_REGIME": 2}
    _style_ord = {"尾盘潜伏": 0, "承接低吸": 1, "主线起爆": 2, "竞价狙击": 3}
    rows_out.sort(key=lambda r: (
        _gate_ord.get(r["gate_status"], 9),
        0 if r["buyable_status"] == "可买" else 1,
        _style_ord.get(r["buy_style"], 9),
        -r["confluence_count"],
        -r["gradient"],
        -r["score"],
    ))

    allowed_total = sum(1 for r in rows_out if r["gate_status"] == "ALLOW" and r["buyable_status"] != "已封板")

    filtered = rows_out
    if only_allowed:
        filtered = [r for r in filtered if r["gate_status"] != "BLOCKED_BY_REGIME"]
    if only_buyable:
        filtered = [r for r in filtered if r["buyable_status"] != "已封板"]
    if limit > 0:
        filtered = filtered[: int(limit)]

    empty_reason = ""
    if not filtered:
        if regime_light == "RED_DEFENSE" and blocked_cnt > 0:
            empty_reason = f"当前主杀防御红灯，已拦截 {blocked_cnt} 只高风险追涨信号，建议空仓或等尾盘潜伏"
        elif unbuyable_cnt > 0:
            empty_reason = f"候选 {unbuyable_cnt} 只均已封板不可买，暂不追高"
        else:
            empty_reason = "当前暂无满足门禁与可买度条件的精选标的"

    return {
        "trade_date": day,
        "regime_light": regime_light,
        "total_raw": len(rows_out),
        "allowed_count": allowed_total,
        "blocked_count": blocked_cnt,
        "unbuyable_count": unbuyable_cnt,
        "empty_reason": empty_reason,
        "rows": filtered,
    }
