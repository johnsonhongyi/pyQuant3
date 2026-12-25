# -*- coding: utf-8 -*-
"""
ats/execution_follow/replay_evaluator.py
----------------------------------------
离线只读历史成交回放与可持续迭代评分卡生成器。
读取 TDX 历史成交查询文件 + RAMDisk minute_kline_cache.pkl + tdd.get_tdx_Exp_day_to_df，
对每笔持仓逐分钟严格因果回放策略信号，输出：
- 实盘实际盈亏 vs 策略机械执行理论盈亏
- 首报减仓/清仓时间点与提前预警分钟数/天数
- UTF-8 无 BOM Markdown + JSON 基线评分卡至 logs/follow_iteration/
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ats.execution_follow.contracts import (
    ACT_EXIT_ALL,
    ACT_REDUCE_33,
    ACT_REDUCE_50,
    PHASE_HOLDING,
    FollowPositionState,
    IntradayBar,
    norm_code6,
    safe_float,
)
from ats.execution_follow.feature_engine import IncrementalVWAPFeatureEngine
from ats.execution_follow.ramdisk_tdx_feed import RamdiskTdxDataFeed
from ats.execution_follow.strategy_base import BaseFollowStrategy

logger = logging.getLogger("ats.execution_follow.replay")


@dataclass
class ReplayTradeResult:
    code: str
    name: str
    buy_date: str
    buy_price: float
    buy_shares: int
    buy_amt: float
    actual_exit_date: str
    actual_avg_sell: float
    actual_pnl: float
    actual_pnl_pct: float
    strat_first_signal_dt: str
    strat_first_signal_rule: str
    strat_first_signal_price: float
    strat_exit_date: str
    strat_avg_sell: float
    strat_pnl: float
    strat_pnl_pct: float
    delta_pnl: float
    note: str = ""


def _default_report_dir() -> Path:
    try:
        from sys_utils import get_app_root
        return Path(get_app_root()) / "logs" / "follow_iteration"
    except Exception:
        import tempfile
        return Path(tempfile.gettempdir()) / "follow_iteration"


def _decode_text_auto(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("gb18030", errors="ignore")


def parse_trade_round_trips(
    trade_file: str | Path, *, min_cost_yuan: float = 30000.0
) -> List[Dict[str, Any]]:
    """解析通达信历史成交查询文本并重建大仓位买入->卖出回合（FIFO 合并）。"""
    p = Path(trade_file)
    if not p.is_file():
        return []
    lines = _decode_text_auto(p).splitlines()
    fills = []
    for ln in lines:
        parts = ln.split()
        if len(parts) < 15 or not re.match(r"^202\d{5}$", parts[0]):
            continue
        dt, tm, code, name, side = parts[0], parts[1], norm_code6(parts[3]), parts[4], parts[5]
        if side not in ("买入", "卖出") or code.startswith(("204", "131", "719", "371", "070")):
            continue
        px = safe_float(parts[6])
        qty = int(round(safe_float(parts[7])))
        if px <= 0.0 or qty <= 0:
            continue
        fills.append((f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}", tm, code, name, side, px, qty))

    fills.sort(key=lambda x: (x[0], x[1]))
    by_code: Dict[str, List[Any]] = defaultdict(list)
    for f in fills:
        by_code[f[2]].append(f)

    trips: List[Dict[str, Any]] = []
    for code, fl in by_code.items():
        qty_held = 0
        cost_sum = 0.0
        entry_dt = ""
        entry_tm = ""
        name = fl[0][3]
        sells: List[Tuple[str, str, float, int]] = []
        for ds, tm, _c, nm, side, px, qty in fl:
            name = nm or name
            if side == "买入":
                if qty_held == 0:
                    entry_dt, entry_tm = ds, tm
                    sells = []
                qty_held += qty
                cost_sum += px * qty
            else:
                if qty_held <= 0:
                    continue
                avg_c = cost_sum / qty_held
                sq = min(qty_held, qty)
                sells.append((ds, tm, px, sq))
                qty_held -= sq
                cost_sum -= avg_c * sq
                if qty_held == 0:
                    tot_sq = sum(x[3] for x in sells)
                    tot_cost = (cost_sum + sum(avg_c * x[3] for x in sells))
                    # 精确按总买入成本
                    buy_px = (sum(x[2] * x[3] for x in sells) - sum((x[2] - avg_c) * x[3] for x in sells)) / max(1, tot_sq)
                    sell_amt = sum(x[2] * x[3] for x in sells)
                    if buy_px * tot_sq >= min_cost_yuan:
                        trips.append({
                            "code": code, "name": name,
                            "buy_date": entry_dt, "buy_time": entry_tm,
                            "buy_price": round(buy_px, 4), "buy_shares": tot_sq,
                            "buy_amt": round(buy_px * tot_sq, 2),
                            "actual_exit_date": sells[-1][0],
                            "actual_avg_sell": round(sell_amt / max(1, tot_sq), 4),
                            "actual_pnl": round(sell_amt - buy_px * tot_sq, 2),
                            "is_open": False,
                        })
                    cost_sum = 0.0
                    sells = []
        if qty_held > 0 and cost_sum >= min_cost_yuan * 0.5:
            buy_px = cost_sum / qty_held
            trips.append({
                "code": code, "name": name,
                "buy_date": entry_dt, "buy_time": entry_tm,
                "buy_price": round(buy_px, 4), "buy_shares": qty_held,
                "buy_amt": round(cost_sum, 2),
                "actual_exit_date": "",
                "actual_avg_sell": 0.0,
                "actual_pnl": 0.0,
                "is_open": True,
            })
    trips.sort(key=lambda x: x["buy_date"])
    return trips


def replay_single_trip(
    trip: Dict[str, Any],
    *,
    feed: RamdiskTdxDataFeed,
    strategy: BaseFollowStrategy,
) -> ReplayTradeResult:
    """对单笔持仓回合执行严格因果逐分钟回放。"""
    code = trip["code"]
    buy_date = trip["buy_date"]
    buy_px = float(trip["buy_price"])
    buy_shares = int(trip["buy_shares"])
    buy_amt = float(trip["buy_amt"])
    actual_pnl = float(trip["actual_pnl"])
    actual_avg_sell = float(trip["actual_avg_sell"])
    actual_exit_date = str(trip["actual_exit_date"] or "")

    bars = feed.load_multiday_bars(code, max_days=20)
    post_bars = [b for b in bars if b.date > buy_date]
    if not post_bars:
        return ReplayTradeResult(
            code=code, name=trip["name"], buy_date=buy_date, buy_price=buy_px,
            buy_shares=buy_shares, buy_amt=buy_amt,
            actual_exit_date=actual_exit_date, actual_avg_sell=actual_avg_sell,
            actual_pnl=actual_pnl,
            actual_pnl_pct=round(actual_pnl / buy_amt * 100.0, 2) if buy_amt else 0.0,
            strat_first_signal_dt="", strat_first_signal_rule="", strat_first_signal_price=0.0,
            strat_exit_date="", strat_avg_sell=0.0, strat_pnl=actual_pnl,
            strat_pnl_pct=round(actual_pnl / buy_amt * 100.0, 2) if buy_amt else 0.0,
            delta_pnl=0.0, note="无买后分钟缓存样本(跳过对比)",
        )

    # 若首根买后分钟 bar 距买入日超过 7 个自然日，说明分钟缓存已过期缺失买后首周，跳过失真对比
    try:
        d_buy = datetime.datetime.strptime(buy_date, "%Y-%m-%d").date()
        d_first = datetime.datetime.strptime(post_bars[0].date, "%Y-%m-%d").date()
        if (d_first - d_buy).days > 7:
            return ReplayTradeResult(
                code=code, name=trip["name"], buy_date=buy_date, buy_price=buy_px,
                buy_shares=buy_shares, buy_amt=buy_amt,
                actual_exit_date=actual_exit_date, actual_avg_sell=actual_avg_sell,
                actual_pnl=actual_pnl,
                actual_pnl_pct=round(actual_pnl / buy_amt * 100.0, 2) if buy_amt else 0.0,
                strat_first_signal_dt="", strat_first_signal_rule="", strat_first_signal_price=0.0,
                strat_exit_date="", strat_avg_sell=0.0, strat_pnl=actual_pnl,
                strat_pnl_pct=round(actual_pnl / buy_amt * 100.0, 2) if buy_amt else 0.0,
                delta_pnl=0.0, note="分钟缓存起点晚于买后7日(跳过对比)",
            )
    except Exception:
        pass

    engine = IncrementalVWAPFeatureEngine()
    pos = FollowPositionState(
        code=code, name=trip["name"], strategy_id=strategy.strategy_id,
        cost_price=buy_px, initial_shares=buy_shares,
        current_shares=buy_shares, sellable_shares=buy_shares,
        buy_date=buy_date, days_held=1, phase=PHASE_HOLDING,
        highest_price_since_entry=buy_px,
    )

    days = sorted({b.date for b in post_bars})
    first_sig_dt = ""
    first_sig_rule = ""
    first_sig_px = 0.0
    sold_cash = 0.0
    sold_qty = 0
    last_close = post_bars[-1].close
    exit_date = ""

    for day in days:
        if pos.current_shares <= 0:
            break
        daily_ctx = feed.load_daily_context(code, full=False, asof_date=day)
        engine.set_daily_context(code, daily_ctx)
        day_bars = [b for b in post_bars if b.date == day]
        cum_vol = 0.0
        cum_amt = 0.0
        day_hi = 0.0
        day_lo = 1e18
        day_op = day_bars[0].open
        for b in day_bars:
            if pos.current_shares <= 0:
                break
            cum_vol += max(0.0, b.volume)
            amt = b.amount if b.amount > 0.0 else (b.close * b.volume)
            cum_amt += max(0.0, amt)
            day_hi = max(day_hi, b.high, b.close)
            day_lo = min(day_lo, b.low, b.close)
            last_close = b.close
            hhmm_int = int(b.hhmm.replace(":", "")) if ":" in b.hhmm else 1000
            feat = engine.update_quote(
                {
                    "code": code, "name": trip["name"],
                    "trade_date": day, "hhmm_int": hhmm_int,
                    "price": b.close, "open": day_op, "high": day_hi, "low": day_lo,
                    "prev_close": daily_ctx.prev_close,
                    "vol_shares": cum_vol, "amount_yuan": cum_amt,
                },
                now_ts=b.ts,
            )
            if feat.price > pos.highest_price_since_entry:
                pos.highest_price_since_entry = feat.price
            if pos.cost_price > 0:
                pos.peak_pnl_pct = max(pos.peak_pnl_pct, (pos.highest_price_since_entry / pos.cost_price - 1.0) * 100.0)

            sig = strategy.evaluate_position(pos, feat, b.ts)
            if sig.is_sell_action and sig.suggested_shares > 0:
                if not first_sig_dt:
                    first_sig_dt = f"{day} {b.hhmm}"
                    first_sig_rule = sig.rule_id
                    first_sig_px = b.close
                qty = min(pos.current_shares, int(sig.suggested_shares))
                if sig.action == ACT_EXIT_ALL:
                    qty = pos.current_shares
                sold_cash += qty * b.close
                sold_qty += qty
                pos.current_shares -= qty
                pos.sellable_shares = pos.current_shares
                if pos.current_shares <= 0:
                    exit_date = day
                elif sig.action in (ACT_REDUCE_33, ACT_REDUCE_50):
                    pos.phase = "REDUCED_1"

    # 若期末仍有仓位按末价市值估算；在手仓位实盘盈亏按总买入股数 * 末价 - 买入金额计算！
    rem_val = pos.current_shares * last_close
    strat_avg_sell = (sold_cash + rem_val) / max(1, buy_shares)
    strat_pnl = round((sold_cash + rem_val) - buy_amt, 2)
    act_pnl = round(buy_shares * last_close - buy_amt, 2) if trip["is_open"] else actual_pnl
    act_avg_s = last_close if trip["is_open"] else actual_avg_sell
    act_pct = round(act_pnl / buy_amt * 100.0, 2) if buy_amt else 0.0
    strat_pct = round(strat_pnl / buy_amt * 100.0, 2) if buy_amt else 0.0
    return ReplayTradeResult(
        code=code, name=trip["name"], buy_date=buy_date, buy_price=buy_px,
        buy_shares=buy_shares, buy_amt=buy_amt,
        actual_exit_date=actual_exit_date or ("持仓中" if trip["is_open"] else ""),
        actual_avg_sell=round(act_avg_s, 3), actual_pnl=act_pnl, actual_pnl_pct=act_pct,
        strat_first_signal_dt=first_sig_dt, strat_first_signal_rule=first_sig_rule,
        strat_first_signal_price=round(first_sig_px, 3),
        strat_exit_date=exit_date or "期末估值",
        strat_avg_sell=round(strat_avg_sell, 3), strat_pnl=strat_pnl, strat_pnl_pct=strat_pct,
        delta_pnl=round(strat_pnl - act_pnl, 2),
        note="在手仓位按末价对照" if trip["is_open"] else "",
    )


def run_replay_scorecard(
    trade_file: str | Path,
    *,
    feed: RamdiskTdxDataFeed,
    strategy: BaseFollowStrategy,
    min_cost_yuan: float = 30000.0,
    save_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """运行全量历史成交回放并生成 UTF-8 无 BOM Markdown + JSON 评分卡。"""
    trips = parse_trade_round_trips(trade_file, min_cost_yuan=min_cost_yuan)
    results: List[ReplayTradeResult] = []
    for tr in trips:
        results.append(replay_single_trip(tr, feed=feed, strategy=strategy))

    covered = [r for r in results if not r.note.endswith("(跳过对比)")]
    tot_actual = round(sum(r.actual_pnl for r in covered), 2)
    tot_strat = round(sum(r.strat_pnl for r in covered), 2)
    tot_delta = round(tot_strat - tot_actual, 2)

    out_dir = Path(save_dir) if save_dir else _default_report_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    json_path = out_dir / f"replay_scorecard_{stamp}.json"
    md_path = out_dir / f"replay_scorecard_{stamp}.md"

    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "strategy_id": strategy.strategy_id,
        "strategy_version": strategy.version,
        "trade_file": str(trade_file),
        "total_trips": len(results),
        "covered_trips": len(covered),
        "actual_pnl_total": tot_actual,
        "strat_pnl_total": tot_strat,
        "delta_pnl_total": tot_delta,
        "params": dict(strategy.params),
        "results": [asdict(r) for r in results],
        "json_path": str(json_path),
        "md_path": str(md_path),
    }
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        f"# 实盘跟单策略回放评分卡 ({summary['generated_at']})",
        "",
        f"- 策略：`{strategy.strategy_id}` v`{strategy.version}`",
        f"- 样本覆盖：**{len(covered)} / {len(results)}** 笔（受本地 `minute_kline_cache.pkl` 保留天数约束）",
        f"- 实盘盈亏合计：**{tot_actual:+,.1f} 元** | 策略机械盈亏合计：**{tot_strat:+,.1f} 元** | 净改善：**{tot_delta:+,.1f} 元**",
        "",
        "| 代码 | 名称 | 买入日 | 买入价 | 实盘盈亏 | 策略首报时刻 | 首报规则 | 策略盈亏 | 净改善 | 备注 |",
        "|---|---|---|---:|---:|---|---|---:|---:|---|",
    ]
    for r in covered:
        md_lines.append(
            f"| {r.code} | {r.name} | {r.buy_date} | {r.buy_price:.2f} | "
            f"{r.actual_pnl:+,.0f} ({r.actual_pnl_pct:+.2f}%) | {r.strat_first_signal_dt or '-'} | "
            f"{r.strat_first_signal_rule or '-'} | {r.strat_pnl:+,.0f} ({r.strat_pnl_pct:+.2f}%) | "
            f"{r.delta_pnl:+,.0f} | {r.note} |"
        )
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return summary


def run_pendulum_escape_watchlist_replay(
    codes: List[str],
    *,
    feed: RamdiskTdxDataFeed,
    days: int = 20,
) -> Dict[str, Any]:
    """
    对关注池/持仓股批量回放「钟摆逃逸」异动信号，统计 T+1 最高冲高与波段胜率，
    供实盘盘后复盘与参数迭代验证。
    """
    from ats.execution_follow.contracts import norm_code6, resolve_cn_stock_name

    clean_codes = list(dict.fromkeys([norm_code6(c) for c in (codes or []) if norm_code6(c)]))
    all_events: List[Dict[str, Any]] = []
    req_days = max(5, int(days))
    for c in clean_codes:
        try:
            d_ctx = feed.load_daily_context(c, full=True)
            bars = feed.fetch_multiday_intraday_from_tdx(c, days=req_days)
            if not bars:
                bars = feed.load_multiday_bars(c, max_days=req_days)
            if not bars:
                continue
            eng = IncrementalVWAPFeatureEngine()
            eng.set_daily_context(c, d_ctx)
            eng.seed_multiday_bars(c, bars)
            pl = eng.get_mini_chart_payload(c, max_days=req_days)
            nm = resolve_cn_stock_name(c, pl.get("name", ""))
            for ev in (pl.get("escape_events") or []):
                row = dict(ev)
                row["code"] = c
                row["name"] = nm
                all_events.append(row)
        except Exception as exc:
            logger.debug("[replay_evaluator] 逃逸回放 %s 异常: %s", c, exc)

    all_events.sort(key=lambda e: (str(e.get("entry_date", "")), str(e.get("entry_hhmm", ""))), reverse=True)
    cnt = len(all_events)
    wins = sum(1 for e in all_events if float(e.get("wave_pnl_pct", 0.0)) > 0 or float(e.get("t1_high_pct", 0.0)) >= 1.5)
    avg_t1 = (sum(float(e.get("t1_high_pct", 0.0)) for e in all_events) / cnt) if cnt else 0.0
    avg_pnl = (sum(float(e.get("wave_pnl_pct", 0.0)) for e in all_events) / cnt) if cnt else 0.0
    return {
        "mode": "pendulum_escape",
        "codes_count": len(clean_codes),
        "days": req_days,
        "total_signals": cnt,
        "win_count": wins,
        "win_rate_pct": round(wins / cnt * 100.0, 1) if cnt else 0.0,
        "avg_t1_high_pct": round(avg_t1, 2),
        "avg_wave_pnl_pct": round(avg_pnl, 2),
        "events": all_events,
    }

