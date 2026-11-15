"""接续已有分钟缓存与梯度事件；历史证据不能冒充实时入席或实盘发现。"""
from __future__ import annotations

import copy
import math


_STRIP_STRENGTH_KEYS = ("points", "definition", "estimate_method")


def _compact_strength(strength):
    """精简并浅拷贝结构强度字典：剥离固定说明长文本与原始点列，彻底消除 deepcopy。"""
    if not isinstance(strength, dict):
        return strength
    out = {}
    for k, v in strength.items():
        if k in _STRIP_STRENGTH_KEYS:
            continue
        if k in ("local_turnover", "daily_turnover") and isinstance(v, dict):
            out[k] = {sk: sv for sk, sv in v.items() if sk not in _STRIP_STRENGTH_KEYS}
        elif isinstance(v, dict):
            out[k] = dict(v)
        else:
            out[k] = v
    return out


def record_strength(history, code, day, ts, price, strength, source):
    """每根三分钟只计一次承接，保留阶段变化及日摘要；不保留无限 tick。"""
    rows = history.setdefault(code, [])
    row = next((r for r in rows if r["trade_date"] == day), None)
    if row is None:
        row = dict(trade_date=day, first_ts=ts, last_ts=0.0, source=source,
                   first_qualified_ts=0.0, supported_bars=0, supported_buckets=[], peak_score=0.0, changes=[])
        rows.append(row)
        rows.sort(key=lambda r: r["trade_date"])
        del rows[:-10]
    if ts <= row["last_ts"]:
        return
    score = float(strength.get("score") or 0)
    stage = strength.get("stage", "NONE")
    if strength.get("qualified") and not row["first_qualified_ts"]:
        row["first_qualified_ts"] = ts
    if strength.get("vwap_supported"):
        buckets = row.setdefault("supported_buckets", [])
        bucket = int(ts // 180)
        if bucket not in buckets:
            buckets.append(bucket)
        row["supported_bars"] = len(buckets)
    if stage != row.get("stage"):
        row["changes"].append(dict(ts=ts, stage=stage, score=score))
        del row["changes"][:-24]
    row["sources"] = sorted(set(row.get("sources", [row["source"]])) | {source})
    row.update(last_ts=ts, last_price=price, stage=stage, score=score, source=source,
               qualified=bool(strength.get("qualified")),
               peak_score=max(row["peak_score"], score),
               strength=_compact_strength(strength))
    row["observed_peak_price"] = max(row.get("observed_peak_price", price), price)
    row["observed_max_drawdown_pct"] = max(row.get("observed_max_drawdown_pct", 0.0),
        (row["observed_peak_price"] - price) / row["observed_peak_price"] * 100 if row["observed_peak_price"] > 0 else 0.0)


def merge_day(old, new):
    latest = new if new.get("last_ts", 0) >= old.get("last_ts", 0) else old
    merged = copy.deepcopy(latest)
    merged["first_ts"] = min(old["first_ts"], new["first_ts"])
    first = [r.get("first_qualified_ts", 0) for r in (old, new) if r.get("first_qualified_ts", 0) > 0]
    merged["first_qualified_ts"] = min(first) if first else 0.0
    merged["peak_score"] = max(old.get("peak_score", 0), new.get("peak_score", 0))
    observed_peaks = [r["observed_peak_price"] for r in (old, new) if r.get("observed_peak_price", 0) > 0]
    if observed_peaks:
        merged["observed_peak_price"] = max(observed_peaks)
        last_price = merged.get("last_price")
        drawdown = ((merged["observed_peak_price"] - last_price) / merged["observed_peak_price"] * 100
                    if last_price is not None and last_price > 0 else 0.0)
        merged["observed_max_drawdown_pct"] = max(old.get("observed_max_drawdown_pct", 0),
                                                   new.get("observed_max_drawdown_pct", 0), drawdown)
    merged["supported_buckets"] = sorted(set(old.get("supported_buckets", [])) | set(new.get("supported_buckets", [])))
    merged["supported_bars"] = max(len(merged["supported_buckets"]), old.get("supported_bars", 0), new.get("supported_bars", 0))
    changes = {(r["ts"], r["stage"]): r for row in (old, new) for r in row.get("changes", [])}
    merged["changes"] = sorted(changes.values(), key=lambda r: r["ts"])[-24:]
    merged["sources"] = sorted(set(old.get("sources", [old.get("source", "unknown")]))
                               | set(new.get("sources", [new.get("source", "unknown")])))
    merged["signals"] = copy.deepcopy(old.get("signals", {}))
    for kind, signal in new.get("signals", {}).items():
        previous = merged["signals"].get(kind)
        if previous is None:
            merged["signals"][kind] = copy.deepcopy(signal)
        else:
            latest_signal = signal if signal.get("last_ts", 0) >= previous.get("last_ts", 0) else previous
            merged["signals"][kind] = dict(copy.deepcopy(latest_signal),
                first_ts=min(previous["first_ts"], signal["first_ts"]))
    for key in ("first_observed_ts", "first_observed_ts_today", "sustained_bars", "max_drawdown_pct", "seat"):
        if key in new:
            merged[key] = new[key]
    merged["listed"] = bool(old.get("listed") or new.get("listed"))
    merged["tracking_reserve"] = bool(old.get("tracking_reserve") or new.get("tracking_reserve"))
    return merged


def build_history(replay, context, asof_ts, root=None, limit=5):
    """复用回放的真实bar发布时点和结构判定；严格截断到asof，不连接实盘执行。"""
    from ats.fusion.adapter import today_str
    from ats.fusion.hot_pool import evaluate_10v_quality
    from ats.fusion.replay import native_bar_volume_ratio
    from ats.fusion.structure_strength import build_structure_strength

    day = today_str(asof_ts)
    days = [d for d in replay.days() if d <= day][-limit:]
    history = {}
    diagnostics = dict(status="complete", days=days, source="minute_cache_published_proxy",
                       asof_ts=asof_ts, bars=0, codes=0, signal_events=0, errors=[])
    context_ready = getattr(context, "ok", True) and callable(getattr(context, "asof", None))
    if not context_ready:
        diagnostics.update(status="unavailable", errors=["daily_context_unavailable"])
    read_day = getattr(replay, "_read_day", replay._slice_day)
    for trade_day in days:
        for code in sorted(replay.cache):
            if not code.startswith(("00", "30", "60", "68", "43", "83", "87", "92")):
                continue
            series = read_day(code, trade_day)
            daily = context.asof(code, trade_day) if context_ready else {}
            if series is None or not daily:
                continue
            ratios = native_bar_volume_ratio(series["volume"])
            observation = dict(freshness="same_day", trade_date=trade_day,
                               vwap={"timing": {"freshness": "same_day"}})
            high, low = 0.0, float("inf")
            local = {}
            for i, ts in enumerate(series["ts"]):
                if ts > asof_ts:
                    break
                high = max(high, float(series["high"][i]))
                low = min(low, float(series["low"][i]))
                px = float(series["close"][i])
                volume = float(series["cum_vol"][i])
                vw = float(series["vwap"][i])
                if not all(math.isfinite(v) and v > 0 for v in (px, volume, vw)):
                    continue
                quality = evaluate_10v_quality(daily, observation, trade_day,
                    today_vwap=vw, today_volume=volume, evaluated_at=float(ts))
                ref = (quality.dynamic_10v if quality.dynamic_10v_usable else
                       quality.static_10v if quality.static_quality == "verified_amt_vol" else 0)
                quote = dict(price=px, vwap=vw, volume=volume, ratio=float(ratios[i]),
                             high=high, low=low, ts=float(ts), source="minute_cache_published_proxy",
                             bar_open=float(series["open"][i]), bar_volume=float(series["volume"][i]))
                from ats.fusion.local_turnover import advance
                local = advance(local, quote, float(ts))
                strength = build_structure_strength(quote, daily, ref)
                strength["local_turnover"] = {k: v for k, v in local.items() if k != "points"}
                diagnostics["bars"] += 1
                # 从首次真实结构证据开始记录；失效后的轨迹也保留。
                if strength["qualified"] or code in history:
                    record_strength(history, code, trade_day, float(ts), px, strength,
                                    "minute_cache_published_proxy")
        if root:
            from ats.fusion.history_events import HistoricalEvents
            events = HistoricalEvents(root, trade_day)
            diagnostics["errors"].extend(events.stats["errors"])
            for ts, code, kind, data in events.events:
                if ts > asof_ts:
                    continue
                eligible = ((kind == "gradient" and data.get("tier", 0) >= 2 and not data.get("veto"))
                            or (kind == "ledger" and data.get("tier") in ("WATCH", "TRADE")))
                if not eligible:
                    continue
                rows = history.setdefault(code, [])
                row = next((r for r in rows if r["trade_date"] == trade_day), None)
                if row is None:
                    row = dict(trade_date=trade_day, first_ts=ts, last_ts=ts,
                               source="historical_gradient", first_qualified_ts=0.0,
                               supported_bars=0, peak_score=0.0, changes=[])
                    rows.append(row)
                    rows.sort(key=lambda r: r["trade_date"])
                    del rows[:-10]
                signal = row.setdefault("signals", {}).setdefault(kind, dict(first_ts=ts))
                signal.update(last_ts=ts, evidence=data)
                diagnostics["signal_events"] += 1
    diagnostics["codes"] = len(history)
    return history, diagnostics
