"""热榜展示：历史/实时分层、确定性优先级及有界详情，不产生交易指令。"""
from html import escape
import math
import unicodedata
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
    strength = ((stock.evidence.get("structure_strength") if fresh else latest.get("strength"))
                or stock.evidence.get("structure_strength") or latest.get("strength") or {})
    stage = strength.get("stage") or latest.get("stage")
    score = finite(stock.watch_score) if fresh and stock.seat != "NONE" else finite(latest.get("score"))
    if score is None:
        score = finite(strength.get("score"))
    observations = [(float(row.get("last_ts") or 0), finite(row.get("last_price"))) for row in history]
    if quote_ts and stock.price > 0:
        observations.append((quote_ts, finite(stock.price)))
    retained = stock.evidence.get("retained_quote") or {}
    if retained.get("ts") and retained.get("price"):
        observations.append((retained["ts"], finite(retained["price"])))
    observations = [(stamp, price) for stamp, price in observations if stamp > 0 and price is not None and price > 0]
    observed_ts, observed_price = max(observations, key=lambda point: point[0]) if observations else (None, None)
    observed_date = time.strftime("%m-%d %H:%M", time.localtime(observed_ts)) if observed_ts and observed_ts > 0 else "未知"
    evidence = dict(stock.evidence.get("selection_evidence") or {})
    stamp = finite(evidence.get("source_ts"))
    if evidence.get("status") == "valid" and (stamp is None or now - stamp > 300):
        evidence.update(status="stale", funds_status="unknown", net_amount_yuan=None,
                        net_ratio_pct=None, sustained_inflow=None, preferred_cap=None)
    if fresh:
        from ats.fusion.finance_evidence import merge_cap
        evidence = merge_cap(evidence, stock.code, stock.price, quote_ts, now,
                             retained=evidence.get("native_finance"))
    local = stock.evidence.get("local_turnover") or strength.get("local_turnover") or {}
    repaired = stage in ("RECLAIM", "TREND_HOLD", "TREND_RETEST")
    chasing = (finite(strength.get("vwap_extension_penalty")) or 0) > 0
    supported_structure = repaired or (stage == "BREAKOUT" and strength.get("qualified") is True)
    local_ts = finite(local.get("last_ts"))
    local_current = local_ts is not None and 0 <= now - local_ts <= 60
    preferred = (fresh and local_current and supported_structure and not chasing and local.get("continuous_positive") is True
                 and local.get("expanding") is True)
    priority = 0 if preferred else 1 if fresh and supported_structure and not chasing else 2 if repaired and not chasing else 3
    labels = ["P1 连续承接确认", "P2 结构初动", "P3 历史修复", "观察待确认"]
    label = labels[priority] + ("·舵手参考" if evidence.get("large_cap_guide") is True else "")
    scores = [(row["trade_date"], finite(row.get("score"))) for row in history if finite(row.get("score")) is not None]
    delta = scores[-1][1] - scores[-2][1] if len(scores) > 1 else None
    sequence = " → ".join(f"{day[5:]}:{value:.1f}" for day,value in scores[-5:])
    sequence_compact = "→".join(f"{value:.1f}" for _,value in scores[-5:])
    changes = latest.get("changes") or []
    changed_ts = finite(changes[-1].get("ts")) if changes else None
    historical_grade = ("趋势增强" if delta is not None and delta > 0 else "趋势回落" if delta is not None and delta < 0 else "趋势延续") if stage == "TREND_HOLD" else STAGES.get(stage, "结构待核")
    if not fresh:
        if stock.last_valid_ts > 0 and stock.seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH"):
            priority, label = 2, {"CORE_LEADER":"R 核心席留存", "TREND_WATCH":"R 趋势席留存", "BOTTOM_WATCH":"R 底部席留存"}[stock.seat]
        else:
            grade = 1 if stage == "BREAKOUT" or (stage == "TREND_HOLD" and delta is not None and delta > 0) else 2 if stage in ("RECLAIM", "TREND_HOLD") else 3 if stage == "TREND_RETEST" else 4
            priority, label = 2 + grade, f"H{grade} {historical_grade}"
    recorded_dd = finite(latest.get("observed_max_drawdown_pct", latest.get("max_drawdown_pct")))
    current_dd = finite(stock.max_drawdown_pct) if stock.last_valid_ts > 0 else None
    drawdown = max(v for v in (current_dd, recorded_dd) if v is not None) if any(v is not None for v in (current_dd,recorded_dd)) else None
    return dict(fresh=fresh, score=score, stage=stage, repaired=repaired, chasing=chasing,
        preferred=preferred, priority=priority, label=label, last_price=observed_price,
        observed_ts=observed_ts, observed_date=observed_date, drawdown=drawdown, evidence=evidence, local=local,
        strength=strength, delta=delta, sequence=sequence, sequence_compact=sequence_compact,
        changed_ts=changed_ts, historical_grade=historical_grade)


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


def project(stocks, histories, now, options, names=None, replay=False):
    """界面与离线验证共用排序/过滤；不改变底层发现集合。"""
    rows = []
    for stock in stocks:
        if options.get("equity_only") and not equity(stock.code):
            continue
        info = presentation(stock, histories.get(stock.code, []), now, replay)
        if options.get("cap_only") and info["evidence"].get("preferred_cap") is not True:
            continue
        if options.get("liquid_only") and info["evidence"].get("liquid") is not True:
            continue
        if matches(info, options, stock, (names or {}).get(stock.code, "")):
            rows.append((stock, info))
    sort = options.get("sort", "priority")
    rows.sort(key=lambda pair: (-(pair[1]["delta"] if pair[1]["delta"] is not None else -1e9) if sort == "delta"
        else -(pair[1]["changed_ts"] or 0) if sort == "evolution" else (-(pair[1]["observed_ts"] or 0)) if sort == "newest"
        else -(pair[1]["score"] or 0) if sort == "score" else pair[1]["priority"],
        not (pair[1]["fresh"] and pair[1]["evidence"].get("preferred_cap") is True),
        -(pair[1]["score"] or 0), pair[0].code))
    count = len(rows)
    limit = options.get("limit", 0)
    return (rows[:limit] if limit else rows), count


def details(stock, history, info, all_history=False):
    def cell(value):
        lines, line, width = [], "", 0
        for char in str(value):
            size = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            if char == "\n" or width + size > 38:
                lines.append(escape(line))
                line, width = "", 0
                if char == "\n":
                    continue
            line += char
            width += size
        if line:
            lines.append(escape(line))
        return "<br>".join(lines)
    def fmt(value):
        value = finite(value)
        return f"{value:.2f}" if value is not None else "未知"
    strength = info.get("strength") or stock.evidence.get("structure_strength") or (history[-1].get("strength", {}) if history else {})
    rows = [("观察层级", info["label"]), ("数据时间", info["observed_date"]),
            ("实时状态", info.get("status_label") or ("有效报价" if info["fresh"] else "历史留存，当前待更新")),
            ("结构强度", fmt(info["score"]) + " / " + STAGES.get(info["stage"], "未确认")),
            ("当前证据", REASONS.get(strength.get("reason"), "见历史轨迹")),
            ("资金口径", "本地方向成交估算；供应商净流入仅作少量核验")]
    external = info["evidence"]
    rows.extend([("真实资金", "连续净流入已确认" if external.get("sustained_inflow") else "未确认（不以量价代理补齐）"),
                 ("流通市值", fmt((external.get("float_cap_yuan") or 0) / 1e8) + "亿" if external.get("float_cap_yuan") else "未知"),
                 ("成交额", fmt((external.get("liquidity_amount_yuan") or 0) / 1e8) + "亿" if external.get("liquidity_amount_yuan") else "未知"),
                 ("历史同钟量能", fmt(strength.get("history_volume_ratio")))])
    local = info.get("local") or {}
    direction_amount = local.get("direction_amount_yuan")
    estimate = direction_amount is None and local.get("estimated_direction_amount_yuan") is not None
    if estimate:
        direction_amount = local["estimated_direction_amount_yuan"]
    rows.extend([("方向成交估算", ("估算" if estimate else "") + fmt(direction_amount) + "元"),
                 ("连续成交承接", "近三窗正向" if local.get("continuous_positive") else "待确认"),
                 ("估算边界", "按涨跌方向分配成交额/量，平价不归属，不代表逐笔主动资金或主力身份")])
    daily = strength.get("daily_turnover") or {}
    if all_history:
        rows.extend([("逐日强度", info.get("sequence") or "无历史强度"),
                     ("回撤口径", "当日已发布分时采样的观测最大回撤，非逐笔完整极值或成交损益"),
                     ("较前日变化", fmt(info.get("delta"))),
                     ("成交证据时间", time.strftime("%m-%d %H:%M", time.localtime(local["last_ts"])) if local.get("last_ts") else "未知"),
                     ("估算方法", local.get("estimate_method") or local.get("definition") or "未采集"),
                     ("方向成交量", fmt(local.get("direction_volume"))),
                     ("上行量占比", fmt(local.get("positive_volume_share") * 100) + "%" if local.get("positive_volume_share") is not None else "未知"),
                     ("历史方向额", fmt(daily.get("direction_amount_yuan")) + "元"),
                     ("日线证据日期", daily.get("asof_date", "未知")),
                     ("股本来源日期", (external.get("native_finance") or {}).get("updated_date", "未知"))])
        if external.get("liquidity_asof_ts"):
            rows.append(("实际成交额时点", time.strftime("%m-%d %H:%M", time.localtime(external["liquidity_asof_ts"]))))
        posthoc = external.get("posthoc") or {}
        if posthoc:
            rows.extend([("55188后验题材", posthoc.get("theme_name") or posthoc.get("hot_tag") or "未知"),
                         ("后验原因", posthoc.get("hot_reason") or posthoc.get("theme_logic") or "未知"),
                         ("后验边界", "用于事后对照，不能证明信号出现前已有催化或主力流入")])
    else:
        wanted = {"观察层级", "数据时间", "实时状态", "结构强度", "当前证据", "真实资金", "流通市值", "连续成交承接"}
        rows = [(key, value) for key, value in rows if key in wanted]
    selected = history if all_history else history[-3:]
    for row in selected:
        stages = [STAGES.get(c.get("stage"), "未确认") for c in row.get("changes", [])]
        transitions = "→".join(stages[-3:])
        summary = (f"{row['trade_date']} {STAGES.get(row.get('stage'), '信号留存')}\n"
                   f"强度 {fmt(row.get('score'))}，承接 {row.get('supported_bars', 0)}窗\n"
                   f"{SOURCES.get(row.get('source'), '归档证据')}" + (f"；阶段 {transitions}" if transitions else ""))
        if not all_history:
            summary = f"{row['trade_date']} {STAGES.get(row.get('stage'), '信号留存')} {fmt(row.get('score'))}"
        rows.append(("连续强弱轨迹", summary))
    if not all_history:
        rows.append(("更多历史", f"共{len(history)}日，双击入池来源查看完整详情"))
    return '<table width="420" cellspacing="5">' + "".join(
        f'<tr><td width="80" valign="top"><b>{cell(key)}</b></td><td>{cell(value)}</td></tr>' for key, value in rows) + '</table>'
