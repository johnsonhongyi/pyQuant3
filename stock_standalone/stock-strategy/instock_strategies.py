"""InStock (9988) multi-strategy signal scanner, multi-day pullback/lurking analyzer,
and empirical cohort performance tracker for the CN paper follower.

Connects to http://192.168.50.60:9988/instock/api_data across multiple quantitative
strategy tables:
  - cn_stock_strategy_keep_increasing      (均线多头 · 趋势潜伏)
  - cn_stock_strategy_enter                (放量上涨 · 多日异动与缩量回踩企稳)
  - cn_stock_strategy_parking_apron        (停机坪 · 涨停后高位强势横盘潜伏)
  - cn_stock_strategy_backtrace_ma250      (回踩年线 · 重要均线缩量回踩)
  - cn_stock_strategy_breakthrough_platform(突破平台 · 平台突破与回踩确认)
  - cn_stock_strategy_high_tight_flag      (高而窄的旗形 · 强势整理潜伏)
  - cn_stock_strategy_turtle_trade         (海龟交易法则 · 通道突破共振)
"""
import json
import math
import os
import urllib.parse
import urllib.request

DEFAULT_URL = "http://192.168.50.60:9988"
DEFAULT_SETTINGS = {
    "enabled": True,
    "interval_seconds": 600,
    "lookback_days": 5,
    "max_symbols": 30,
    "merge_limit": 12,
    "min_score": 52,
}

STRATEGIES = (
    {
        "table": "cn_stock_strategy_keep_increasing",
        "key": "keep_increasing",
        "label": "均线多头",
        "default_playbook": "lurking",
        "default_route": "instock_keep_increasing",
        "weight": 18.0,
        "max_rows": 80,
    },
    {
        "table": "cn_stock_strategy_enter",
        "key": "enter",
        "label": "放量上涨",
        "default_playbook": "pullback",
        "default_route": "instock_pullback",
        "weight": 17.0,
        "max_rows": 100,
    },
    {
        "table": "cn_stock_strategy_parking_apron",
        "key": "parking_apron",
        "label": "停机坪",
        "default_playbook": "lurking",
        "default_route": "instock_lurking",
        "weight": 16.0,
        "max_rows": 80,
    },
    {
        "table": "cn_stock_strategy_backtrace_ma250",
        "key": "backtrace_ma250",
        "label": "回踩年线",
        "default_playbook": "pullback",
        "default_route": "instock_pullback",
        "weight": 15.0,
        "max_rows": 80,
    },
    {
        "table": "cn_stock_strategy_breakthrough_platform",
        "key": "breakthrough_platform",
        "label": "突破平台",
        "default_playbook": "breakout",
        "default_route": "instock_breakout",
        "weight": 15.0,
        "max_rows": 80,
    },
    {
        "table": "cn_stock_strategy_high_tight_flag",
        "key": "high_tight_flag",
        "label": "高紧旗形",
        "default_playbook": "lurking",
        "default_route": "instock_lurking",
        "weight": 16.0,
        "max_rows": 60,
    },
    {
        "table": "cn_stock_strategy_turtle_trade",
        "key": "turtle_trade",
        "label": "海龟突破",
        "default_playbook": "breakout",
        "default_route": "instock_breakout",
        "weight": 10.0,
        "max_rows": 60,
    },
)

STRATEGY_BY_KEY = {item["key"]: item for item in STRATEGIES}
STRATEGY_BY_TABLE = {item["table"]: item for item in STRATEGIES}

DEFAULT_ROUTE_WEIGHTS = {
    "instock_keep_increasing": 8,
    "instock_pullback": 8,
    "instock_lurking": 7,
    "instock_breakout": 6,
    "theme_trend": 4,
    "strong": 4,
    "limit_up": 0,
}


def _num(value, default=None):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _symbol(value):
    import auto_follow as af
    try:
        return af.symbol(value)
    except (ValueError, TypeError):
        return None


def settings(cfg):
    execution = (cfg or {}).get("execution") or {}
    return {**DEFAULT_SETTINGS, **(execution.get("instock_scan") or {})}


def route_weights(cfg):
    execution = (cfg or {}).get("execution") or {}
    signal_cfg = execution.get("signal") or {}
    configured = signal_cfg.get("route_weights") or {}
    merged = dict(DEFAULT_ROUTE_WEIGHTS)
    for k, v in configured.items():
        val = _num(v)
        if val is not None:
            merged[k] = max(-8, min(14, int(round(val))))
    return merged


def recent_trading_days(today, calendar, count=5):
    """Return up to ``count`` trading days ending on or before ``today`` (newest first)."""
    days = []
    cur = today
    for _ in range(max(1, count * 2)):
        if len(days) >= count:
            break
        try:
            if not days and calendar.is_trading_day(cur, "CN"):
                days.append(cur)
            prev = calendar.prev_trading_day(cur, market="CN")
            if not prev or prev == cur:
                break
            days.append(prev)
            cur = prev
        except Exception:
            break
    if not days:
        days = [today]
    return days[:count]


def fetch_table_rows(table_name, trade_date, base_url=None, timeout=12, limit=120, fetcher=None):
    """Fetch strategy rows from InStock 9988 web API for one table and date."""
    if callable(fetcher):
        return fetcher(table_name, trade_date) or []
    base = (base_url or os.environ.get("EASY_STOCK_INSTOCK_URL", DEFAULT_URL)).rstrip("/")
    query = urllib.parse.urlencode({"name": table_name, "date": trade_date, "length": int(limit)})
    url = f"{base}/instock/api_data?{query}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        import market_cache
        with market_cache.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except ImportError:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    if isinstance(payload, dict):
        rows = payload.get("data")
        return rows if isinstance(rows, list) else []
    return payload if isinstance(payload, list) else []


def extract_rates(row, max_horizon=10):
    """Extract ordered non-null forward returns rate_1..rate_N from an InStock strategy row."""
    rates = []
    rate_map = {}
    for k in range(1, max_horizon + 1):
        val = _num(row.get(f"rate_{k}"))
        if val is not None:
            rates.append(val)
            rate_map[f"rate_{k}"] = val
    return rates, rate_map


def classify_multi_day_signal(symbol, name, hits, weights=None):
    """Classify a stock's multi-day strategy hits into pullback / lurking / breakout playbooks.

    Returns a rich candidate dict or None if the post-signal trajectory is broken/overextended.
    """
    if not hits or "ST" in str(name or "").upper():
        return None
    weights = weights or DEFAULT_ROUTE_WEIGHTS
    # Sort hits from newest (smallest age) to oldest (largest age)
    ordered = sorted(hits, key=lambda h: (h.get("age", 99), -STRATEGY_BY_KEY.get(h["key"], {}).get("weight", 10)))
    strategy_keys = []
    strategy_labels = []
    for h in ordered:
        if h["key"] not in strategy_keys:
            strategy_keys.append(h["key"])
            strategy_labels.append(h["label"])

    # Gather multi-day rate trajectories across all hits
    all_rates = []
    for h in ordered:
        if h.get("rates"):
            all_rates.append(h["rates"])
    newest_hit = ordered[0]
    oldest_hit = ordered[-1]
    # Use the most informative rate series (prefer 1..3 day old signal with actual rate tracking)
    tracked_hit = next((h for h in ordered if h.get("age", 0) >= 1 and h.get("rates")), newest_hit)
    rates = tracked_hit.get("rates") or []
    latest_rate = rates[-1] if rates else None
    max_rate = max(rates) if rates else None
    min_rate = min(rates) if rates else None
    retrace = (max_rate - latest_rate) if (max_rate is not None and latest_rate is not None) else 0.0

    # 1. Hard veto: broken post-signal trajectory (cascading losses without stabilization)
    for r_series in all_rates:
        if not r_series:
            continue
        r_last = r_series[-1]
        r_min = min(r_series)
        r_max = max(r_series)
        # If any tracked signal plunged below -7.5% and hasn't reclaimed above -2.5%, reject
        if r_last <= -7.0 or (r_min <= -9.5 and r_last < -1.5):
            return None
        # Monotonic multi-day slide below -5.0%
        if len(r_series) >= 2 and r_last <= -5.0 and r_series[-1] < r_series[-2]:
            return None
        # Deep collapse from post-signal peak (>9.5% drawdown after signal)
        if r_max - r_last >= 9.5 and r_last < 0:
            return None

    # 2. Hard veto: overextended chase (>16% post-signal surge without pullback)
    if latest_rate is not None and latest_rate >= 16.0 and retrace < 2.0:
        return None

    # 3. Determine Playbook, Route, and Pattern
    has_keep = "keep_increasing" in strategy_keys
    has_enter = "enter" in strategy_keys
    has_parking = "parking_apron" in strategy_keys
    has_ma250 = "backtrace_ma250" in strategy_keys
    has_platform = "breakthrough_platform" in strategy_keys
    has_flag = "high_tight_flag" in strategy_keys

    reclaimed = len(rates) >= 2 and rates[-2] < -0.5 and rates[-1] > rates[-2] + 0.8 and rates[-1] >= -4.5
    shallow_pullback = latest_rate is not None and -5.5 <= latest_rate <= 2.5 and (min_rate or 0) >= -6.5
    peak_pullback = (
        max_rate is not None and latest_rate is not None
        and max_rate >= 2.0 and 1.2 <= retrace <= 7.5 and latest_rate >= -4.5
    )

    playbook = "lurking"
    route = "instock_lurking"
    pattern = "多策略潜伏"

    if has_enter and (reclaimed or shallow_pullback or peak_pullback) and any(
        h["key"] == "enter" and h.get("age", 0) >= 1 for h in ordered
    ):
        playbook = "pullback"
        route = "instock_pullback"
        if reclaimed:
            pattern = "放量异动洗盘后回踩翻红"
        elif peak_pullback:
            pattern = "放量异动冲高后缩量回踩"
        else:
            pattern = "放量异动次日缩量回踩"
    elif has_ma250 and (latest_rate is None or -5.0 <= latest_rate <= 6.0):
        playbook = "pullback"
        route = "instock_pullback"
        pattern = "回踩年线企稳" + ("翻红" if reclaimed else "潜伏")
    elif (reclaimed or peak_pullback) and (has_platform or has_parking or has_keep):
        playbook = "pullback"
        route = "instock_pullback"
        pattern = "%s回踩企稳" % ("突破平台" if has_platform else "停机坪" if has_parking else "均线多头")
    elif has_keep:
        playbook = "lurking"
        route = "instock_keep_increasing"
        pattern = "均线多头共振潜伏" if len(strategy_keys) >= 2 else "均线多头趋势潜伏"
    elif has_parking or has_flag:
        playbook = "lurking"
        route = "instock_lurking"
        pattern = "停机坪强势整理潜伏" if has_parking else "高紧旗形整理潜伏"
    elif newest_hit.get("age", 99) <= 1 and (has_enter or has_platform):
        playbook = "breakout"
        route = "instock_breakout"
        pattern = "放量突破平台共振" if (has_enter and has_platform) else ("放量上涨启动" if has_enter else "突破平台启动")
    else:
        # Pure single-hit old turtle_trade without pullback or multi-strategy resonance is too noisy
        if strategy_keys == ["turtle_trade"] and not (reclaimed or peak_pullback) and len(ordered) < 2:
            return None
        playbook = "pullback" if (reclaimed or shallow_pullback or peak_pullback) else "lurking"
        route = "instock_pullback" if playbook == "pullback" else "instock_lurking"
        pattern = "多日异动回踩企稳" if playbook == "pullback" else "通道趋势潜伏"

    # 4. Score the multi-strategy setup (0..100)
    base_weight = max(STRATEGY_BY_KEY.get(k, {}).get("weight", 10.0) for k in strategy_keys)
    score = 38.0 + base_weight
    # Multi-strategy resonance bonus (hitting >=2 distinct strategies, e.g. keep_increasing + enter)
    if len(strategy_keys) >= 3:
        score += 14.0
    elif len(strategy_keys) == 2:
        score += 9.0
    # Multi-day persistence bonus
    if len(ordered) >= 3:
        score += 6.0
    elif len(ordered) == 2:
        score += 3.5

    # Trajectory quality bonus
    if reclaimed:
        score += 10.0
    elif peak_pullback:
        score += 8.0
    elif shallow_pullback:
        score += 6.5
    elif latest_rate is not None and 0.0 <= latest_rate <= 6.5:
        score += 5.5

    # Freshness bonus when today or yesterday also confirmed
    if newest_hit.get("age", 99) == 0:
        score += 5.0
    elif newest_hit.get("age", 99) == 1:
        score += 3.5

    route_bonus = int(weights.get(route, DEFAULT_ROUTE_WEIGHTS.get(route, 6)))
    score = round(min(98.0, max(0.0, score + (route_bonus - 6) * 1.5)), 1)

    return {
        "symbol": symbol,
        "name": name or symbol,
        "route": route,
        "playbook": playbook,
        "pattern": pattern,
        "theme": " · ".join(strategy_labels[:2]),
        "strategies": strategy_keys,
        "strategy_labels": strategy_labels,
        "hit_count": len(ordered),
        "latest_signal_date": newest_hit.get("date"),
        "oldest_signal_date": oldest_hit.get("date"),
        "latest_age_days": newest_hit.get("age", 0),
        "rates": rates[:5],
        "latest_rate": round(latest_rate, 2) if latest_rate is not None else None,
        "max_rate": round(max_rate, 2) if max_rate is not None else None,
        "min_rate": round(min_rate, 2) if min_rate is not None else None,
        "retrace": round(retrace, 2) if retrace else 0.0,
        "reclaimed": bool(reclaimed),
        "score": score,
        "strategy_bonus": max(-6, min(14, route_bonus + (3 if len(strategy_keys) >= 2 else 0) + (2 if reclaimed else 0))),
    }


def compute_cohort_stats(raw_by_table):
    """Summarize multi-day forward return performance from InStock's rate_1..rate_5 columns."""
    cohorts = {}
    for spec in STRATEGIES:
        key = spec["key"]
        entries = raw_by_table.get(key) or []
        r1_list, r3_list = [], []
        for entry in entries:
            rates = entry.get("rates") or []
            if len(rates) >= 1:
                r1_list.append(rates[0])
            if len(rates) >= 2:
                r3_list.append(rates[min(2, len(rates) - 1)])
        series = r3_list if len(r3_list) >= 4 else r1_list
        if series:
            win_rate = sum(1 for v in series if v > 0) / len(series)
            avg_ret = sum(series) / len(series) / 100.0
        else:
            win_rate, avg_ret = None, None
        cohorts[key] = {
            "strategy": key,
            "label": spec["label"],
            "route": spec["default_route"],
            "playbook": spec["default_playbook"],
            "samples": len(series),
            "win": round(win_rate, 4) if win_rate is not None else None,
            "avg": round(avg_ret, 4) if avg_ret is not None else None,
        }
    return cohorts


def refresh(state, now, calendar, cfg, fetcher=None, force=False):
    """Fetch 5-day multi-strategy data from 9988, classify pullback/lurking candidates, and update state."""
    conf = settings(cfg)
    today = now.date().isoformat()
    if not conf.get("enabled", True):
        state["instock_scan"] = {
            "checked_at": now.isoformat(),
            "trade_date": today,
            "rows": [],
            "cohorts": {},
            "errors": ["disabled"],
        }
        return state["instock_scan"]

    prior = state.get("instock_scan") or {}
    try:
        import auto_follow as af
        age = (now - af.stamp(prior["checked_at"])).total_seconds()
    except (KeyError, ValueError, TypeError):
        age = 10 ** 9
    if (
        not force
        and prior.get("trade_date") == today
        and 0 <= age < float(conf.get("interval_seconds", 600))
        and prior.get("rows")
    ):
        return prior

    days = recent_trading_days(today, calendar, int(conf.get("lookback_days", 5)))
    weights = route_weights(cfg)
    by_symbol = {}
    raw_by_table = {spec["key"]: [] for spec in STRATEGIES}
    errors = []

    for spec in STRATEGIES:
        table = spec["table"]
        key = spec["key"]
        label = spec["label"]
        for age_idx, day in enumerate(days):
            try:
                rows = fetch_table_rows(table, day, limit=spec["max_rows"], fetcher=fetcher)
            except Exception as exc:
                errors.append(f"{key}@{day}:{str(exc)[:80]}")
                continue
            for row in rows:
                code = _symbol(row.get("code") or row.get("symbol"))
                name = str(row.get("name") or "").strip()
                if not code or "ST" in name.upper():
                    continue
                rates, rate_map = extract_rates(row)
                hit = {
                    "table": table,
                    "key": key,
                    "label": label,
                    "date": str(row.get("date") or day)[:10],
                    "age": age_idx,
                    "rates": rates,
                    "rate_map": rate_map,
                }
                raw_by_table[key].append(hit)
                item = by_symbol.setdefault(code, {"symbol": code, "name": name or code, "hits": []})
                if name and item["name"] == code:
                    item["name"] = name
                item["hits"].append(hit)

    candidates = []
    counts_by_playbook = {"pullback": 0, "lurking": 0, "breakout": 0}
    for code, info in by_symbol.items():
        classified = classify_multi_day_signal(code, info["name"], info["hits"], weights=weights)
        if not classified:
            continue
        counts_by_playbook[classified["playbook"]] = counts_by_playbook.get(classified["playbook"], 0) + 1
        candidates.append(classified)

    # Sort: prioritize pullback & lurking with higher score, multi-strategy resonance, and recent signal
    playbook_Order = {"pullback": 0, "lurking": 1, "breakout": 2}
    candidates.sort(
        key=lambda c: (
            -c["score"],
            playbook_Order.get(c["playbook"], 9),
            -len(c["strategies"]),
            c["symbol"],
        )
    )
    cohorts = compute_cohort_stats(raw_by_table)
    result = {
        "checked_at": now.isoformat(),
        "trade_date": today,
        "window_dates": days,
        "universe": len(by_symbol),
        "qualified": len(candidates),
        "counts_by_playbook": counts_by_playbook,
        "rows": candidates[: int(conf.get("max_symbols", 30))],
        "cohorts": cohorts,
        "errors": errors[:8],
    }
    state["instock_scan"] = result
    return result


def merge(pool, state, cfg):
    """Merge top qualified InStock multi-strategy (pullback/lurking/breakout) signals into candidate pool."""
    conf = settings(cfg)
    if not conf.get("enabled", True):
        return 0
    user_settings = state.get("settings") or {}
    if user_settings.get("instock_multi", True) is False:
        return 0
    scan = state.get("instock_scan") or {}
    rows = scan.get("rows") or []
    by_code = {c["symbol"]: c for c in pool if "symbol" in c}
    added = 0
    merge_limit = int(conf.get("merge_limit", 12))
    min_score = float(conf.get("min_score", 52))

    for row in rows:
        code = row.get("symbol")
        if not code or row.get("score", 0) < min_score:
            continue
        existing = by_code.get(code)
        meta_fields = {
            "instock_playbook": row.get("playbook"),
            "instock_pattern": row.get("pattern"),
            "instock_strategies": row.get("strategies") or [],
            "instock_labels": row.get("strategy_labels") or [],
            "instock_bonus": row.get("strategy_bonus", 0),
            "instock_score": row.get("score"),
            "instock_latest_rate": row.get("latest_rate"),
            "instock_retrace": row.get("retrace"),
            "instock_reclaimed": row.get("reclaimed"),
            "instock_signal_date": row.get("latest_signal_date"),
        }
        if existing is not None:
            existing.update(meta_fields)
            if not existing.get("theme") or existing.get("theme") == "未标注":
                existing["theme"] = row.get("theme")
            if (row.get("score") or 0) > (existing.get("scan_score") or 0):
                existing["scan_score"] = row.get("score")
            continue
        if added >= merge_limit:
            continue
        candidate = {
            "symbol": code,
            "name": row.get("name") or code,
            "route": row.get("route") or "instock_pullback",
            "theme": row.get("theme") or "多策略优选",
            "streak": 0,
            "scan_score": row.get("score"),
            **meta_fields,
        }
        pool.append(candidate)
        by_code[code] = candidate
        added += 1
    return added
