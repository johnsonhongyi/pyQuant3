"""盘后只读行情补齐；只用于展示，不驱动状态机或交易。"""
import logging
import threading
from datetime import datetime, timezone, timedelta

import pandas as pd
import numpy as np

logger = logging.getLogger(__name__)
_LOCK = threading.Lock()
_CACHE = {}
_TZ = timezone(timedelta(hours=8))


def retained_rows(raw, day, now):
    if raw is None or raw.empty or "ticktime" not in raw or "close" not in raw:
        return {}
    raw = raw.loc[~raw.index.duplicated(keep="last")]
    price = pd.to_numeric(raw["close"], errors="coerce")
    if "trade" in raw:
        price = price.where(price > 0, pd.to_numeric(raw["trade"], errors="coerce"))
    previous = pd.to_numeric(raw.get("llastp", pd.Series(np.nan, index=raw.index)), errors="coerce")
    amounts = pd.to_numeric(raw.get("turnover", pd.Series(np.nan, index=raw.index)), errors="coerce")
    tick = raw["ticktime"].astype(str)
    short = tick.str.fullmatch(r"\d{2}:\d{2}:\d{2}")
    if "dt" in raw:
        tick = tick.where(~short, raw["dt"].astype(str).str[:10] + " " + tick)
    else:
        tick = tick.where(~short)  # 没有日期，绝不能默认成今天。
    parsed = pd.to_datetime(tick, errors="coerce")
    result = {}
    for index, value in price.items():
        code = str(index).split(".")[0].zfill(6)
        date = parsed.loc[index]
        if pd.isna(date) or not np.isfinite(value) or value <= 0:
            continue
        date = date.to_pydatetime()
        stamp = (date.replace(tzinfo=_TZ) if date.tzinfo is None else date.astimezone(_TZ)).timestamp()
        if stamp > now or datetime.fromtimestamp(stamp, _TZ).strftime("%Y-%m-%d") != day:
            continue
        base = previous.loc[index]
        amount = amounts.loc[index]
        result[code] = dict(ts=stamp, price=float(value), amount_yuan=float(amount) if np.isfinite(amount) and amount > 0 else None,
            percent=(float(value / base - 1) * 100 if np.isfinite(base) and base > 0 else None),
            source="sina_readonly_retained", trade_date=day, freshness="retained_not_realtime")
    return result


def load_retained(day, now, force=False):
    """复用TK间隔内的只读结果；失败可自动恢复，不影响原热榜快照。"""
    from ats.fusion.hot_pool_feed import refresh_interval
    ttl = max(30.0, float(refresh_interval(False)))
    with _LOCK:
        cached = _CACHE.get(day)
        if cached and not force and 0 <= now - cached[0] < ttl:
            return cached[1]
        _CACHE.clear()
        _CACHE[day] = (now, {})  # 同一刷新周期内合并失败尝试，之后允许恢复。
    try:
        from JSONData.sina_data import Sina
        reader = Sina(readonly=True)
        reader._snapshot_only = True
        reader.sina_limit_time = refresh_interval(False)
        rows = retained_rows(reader.all, day, now)
        with _LOCK:
            _CACHE[day] = (now, rows)
        return rows
    except Exception:
        logger.warning("[HotPoolRetained] 盘后留存报价读取失败，保留历史，不赋予实时资格", exc_info=True)
        return {}


def overlay(state, rows):
    """只返回独立展示副本，原状态及首次发现/席位/通知完全不变。"""
    if state is None:
        return state
    updates = {}
    for code, stock in state.seats.items():
        quote = rows.get(code)
        old = stock.evidence.get("retained_quote") or {}
        if (quote and quote.get("trade_date") == stock.trade_date and quote.get("source") == "sina_readonly_retained"
                and quote["ts"] >= float(old.get("ts", 0))
                and (not old or any(old.get(k) != quote.get(k) for k in ("ts", "price", "percent", "amount_yuan")))):
            updates[code] = quote
    if not updates:
        return state
    import copy
    result = state.create_ui_snapshot()
    for code, quote in updates.items():
        st = copy.copy(result.seats[code])
        st.evidence = dict(st.evidence)
        st.evidence["retained_quote"] = dict(quote)
        if quote.get("amount_yuan") is not None:
            external = dict(st.evidence.get("selection_evidence") or {"status": "unknown"})
            external.update(liquidity_amount_yuan=quote["amount_yuan"], liquid=quote["amount_yuan"] >= 1e8,
                            liquidity_source="sina_readonly_retained", liquidity_asof_ts=quote["ts"])
            st.evidence["selection_evidence"] = external
        result.seats[code] = st
    result.frame_diagnostics["retained_quote_count"] = len(updates)
    return result
