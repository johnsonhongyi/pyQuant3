"""热榜展示：历史/实时分层、确定性优先级及有界详情，不产生交易指令。"""
from html import escape
import math
import textwrap
import time

STAGES = {"NONE": "未形成结构", "BREAKOUT": "结构突破", "TREND_HOLD": "趋势承接",
          "TREND_RETEST": "趋势回测", "RECLAIM": "结构收复"}
SOURCES = {"minute_cache_published_proxy": "历史分钟", "historical_gradient": "历史梯度",
           "sina_observer_readonly": "实时观察", "live_snapshot": "实时快照",
           "replay_bar": "分钟回放", "live_gradient": "融合梯度"}
REASONS = {"no_price_structure": "结构尚未修复", "below_intraday_vwap": "失去分时均价承接",
           "insufficient_volume_ratio": "短窗量能不足", "missing_volume": "成交量缺失",
           "unverified_10v": "10V尚未核验", "qualified": "结构已确认",
           "retest_observation_only": "回测观察中"}


def finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def equity(code):
    code = str(code)
    return len(code) == 6 and code.isdigit() and code.startswith(
        ("000", "001", "002", "003", "300", "301", "600", "601", "603", "605", "688", "689", "43", "83", "87", "920"))


def presentation(stock, history, now, replay=False):
    quote_ts = finite(stock.evidence.get("last_quote_ts") or stock.last_valid_ts)
    fresh = replay or (quote_ts is not None and quote_ts > 0 and abs(now - quote_ts) <= 60
                       and stock.evidence.get("freshness") not in ("stale", "awaiting_quote", "warming_up"))
    latest = history[-1] if history else {}
    strength = stock.evidence.get("structure_strength") or latest.get("strength") or {}
    stage = strength.get("stage") or latest.get("stage")
    score = finite(stock.watch_score) if fresh and stock.seat != "NONE" else finite(latest.get("score"))
    if score is None:
        score = finite(strength.get("score"))
    observed_price = finite(stock.price) if stock.last_valid_ts > 0 and stock.price > 0 else finite(latest.get("last_price"))
    observed_ts = quote_ts if stock.last_valid_ts > 0 and stock.price > 0 else finite(latest.get("last_ts"))
    observed_date = time.strftime("%m-%d %H:%M", time.localtime(observed_ts)) if observed_ts and observed_ts > 0 else "未知"
    evidence = stock.evidence.get("selection_evidence") or {}
    repaired = stage in ("RECLAIM", "TREND_HOLD", "TREND_RETEST")
    chasing = (finite(strength.get("vwap_extension_penalty")) or 0) > 0
    preferred = (fresh and repaired and not chasing and evidence.get("status") == "valid"
                 and evidence.get("sustained_inflow") is True and evidence.get("preferred_cap") is True
                 and evidence.get("liquid") is True)
    priority = 0 if preferred else 1 if fresh and repaired and not chasing else 2 if repaired and not chasing else 3
    labels = ["P1 资金修复优选", "P2 当前修复", "P3 历史修复", "观察待确认"]
    drawdown = finite(stock.max_drawdown_pct) if stock.last_valid_ts > 0 else finite(
        latest.get("observed_max_drawdown_pct", latest.get("max_drawdown_pct")))
    return dict(fresh=fresh, score=score, stage=stage, repaired=repaired, chasing=chasing,
        preferred=preferred, priority=priority, label=labels[priority], last_price=observed_price,
        observed_ts=observed_ts, observed_date=observed_date, drawdown=drawdown, evidence=evidence)


def matches(info, options, stock, name):
    quality = options.get("quality", "all")
    if quality == "repair" and not info["repaired"]:
        return False
    if quality == "fresh" and not info["fresh"]:
        return False
    if quality == "preferred" and not info["preferred"]:
        return False
    if quality == "history" and info["fresh"]:
        return False
    if options.get("exclude_chasing") and info["chasing"]:
        return False
    minimum = options.get("min_score", 0)
    if minimum > 0 and (info["score"] is None or info["score"] < minimum):
        return False
    query = str(options.get("query") or "").strip().casefold()
    return not query or query in f"{stock.code} {name} {stock.primary_sector}".casefold()


def details(stock, history, info, all_history=False):
    def cell(value):
        return "<br>".join(escape(line) for line in textwrap.wrap(str(value), 28, break_long_words=True))
    def fmt(value):
        value = finite(value)
        return f"{value:.2f}" if value is not None else "未知"
    strength = stock.evidence.get("structure_strength") or (history[-1].get("strength", {}) if history else {})
    rows = [("观察层级", info["label"]), ("数据时间", info["observed_date"]),
            ("实时状态", info.get("status_label") or ("有效报价" if info["fresh"] else "历史留存，当前待更新")),
            ("结构强度", fmt(info["score"]) + " / " + STAGES.get(info["stage"], "未确认")),
            ("当前证据", REASONS.get(strength.get("reason"), "见历史轨迹")),
            ("资金口径", "量价结构与真实供应商资金证据分别核验")]
    external = info["evidence"]
    rows.extend([("真实资金", "连续净流入已确认" if external.get("sustained_inflow") else "未确认（不以量价代理补齐）"),
                 ("流通市值", fmt((external.get("float_cap_yuan") or 0) / 1e8) + "亿" if external.get("float_cap_yuan") else "未知"),
                 ("成交额", fmt((external.get("liquidity_amount_yuan") or 0) / 1e8) + "亿" if external.get("liquidity_amount_yuan") else "未知"),
                 ("历史同钟量能", fmt(strength.get("history_volume_ratio")))])
    selected = history if all_history else history[-3:]
    for row in selected:
        stages = [STAGES.get(c.get("stage"), "未确认") for c in row.get("changes", [])]
        transitions = "→".join(stages[-3:])
        summary = (f"{row['trade_date']} {STAGES.get(row.get('stage'), '信号留存')}\n"
                   f"强度 {fmt(row.get('score'))}，承接 {row.get('supported_bars', 0)}窗\n"
                   f"{SOURCES.get(row.get('source'), '归档证据')}" + (f"；阶段 {transitions}" if transitions else ""))
        rows.append(("连续强弱轨迹", summary))
    if not all_history:
        rows.append(("更多历史", f"共{len(history)}日，双击入池来源查看完整详情"))
    return '<table width="420" cellspacing="5">' + "".join(
        f'<tr><td width="80" valign="top"><b>{cell(key)}</b></td><td>{cell(value)}</td></tr>' for key, value in rows) + '</table>'
