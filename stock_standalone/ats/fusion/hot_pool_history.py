"""接续已有分钟缓存与梯度事件；历史证据不能冒充实时入席或实盘发现。"""
from __future__ import annotations

import copy
import json
import math
import sys
import time
from typing import Tuple


_STRIP_STRENGTH_KEYS = ("points", "definition", "estimate_method")
_CLOSED_DAY_STRENGTH_KEEP_KEYS = (
    "stage", "score", "qualified", "reason", "cost_aligned", "hold_days",
    "cost_lift_pct", "historical_strength_pct", "vwap_bias_pct",
    "vwap_extension_penalty", "breakout_level", "ref_10v", "vwap_supported",
    "open_approx_low", "real_vwap_supported", "open_low_vwap_confirmed",
    "open_low_verified", "open_low_proxy",
)


def compact_closed_day_row(row: dict) -> dict:
    """Compact an already-closed historical day row in-place-safe copy.

    Drops supported_buckets (preserving supported_bars count), strips heavy
    nested dicts from strength (daily_turnover/local_turnover), trims changes
    to last 8 entries, and interns repeated short strings.
    """
    if not isinstance(row, dict):
        return row
    out = dict(row)
    buckets = out.pop("supported_buckets", None)
    if isinstance(buckets, list):
        out["supported_bars"] = max(int(out.get("supported_bars") or 0), len(buckets))
    strength = out.get("strength")
    if isinstance(strength, dict):
        slim_s = {}
        for k in _CLOSED_DAY_STRENGTH_KEEP_KEYS:
            if k in strength:
                v = strength[k]
                if isinstance(v, str) and len(v) <= 64:
                    v = sys.intern(v)
                slim_s[k] = v
        out["strength"] = slim_s
    changes = out.get("changes")
    if isinstance(changes, list) and len(changes) > 8:
        out["changes"] = changes[-8:]
    for sk in ("trade_date", "stage", "source"):
        sv = out.get(sk)
        if isinstance(sv, str) and len(sv) <= 64:
            out[sk] = sys.intern(sv)
    return out


def open_low_history_trusted(row):
    """旧摘要未保存报价来源，不能证明确认和收盘来自同一来源。"""
    buckets = row.get("open_low_by_quality")
    return isinstance(buckets, dict) and bool(buckets) and all(":v2:" in str(k) for k in buckets)


def _select_open_low_bucket(buckets):
    for quality in ("verified", "proxy"):
        matches = [(k, v) for k, v in buckets.items()
                   if k.split(":", 1)[0] == quality and v.get("confirmed")]
        if matches:
            return max(matches, key=lambda item: (item[1].get("close_held") is not None,
                                                   float(item[1].get("close_ts") or 0.0)))[0]
    return None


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


def advance_open_low_streak(
    prev_first_ts: float,
    prev_last_ts: float,
    prev_streak: int,
    q_ts: float,
    frame_ok: bool,
    min_gap_s: float = 30.0,
    max_gap_s: float = 240.0,
) -> Tuple[float, float, int, bool]:
    """无副作用推进 Open≈Low + 单日 VWAP 跨帧连续确认状态。"""
    if not frame_ok or q_ts <= 0.0:
        return (0.0, 0.0, 0, False)
    if prev_first_ts <= 0.0 or q_ts < prev_last_ts or (q_ts - prev_last_ts) > max_gap_s:
        return (float(q_ts), float(q_ts), 1, False)
    if q_ts == prev_last_ts:
        return (float(prev_first_ts), float(prev_last_ts), int(prev_streak), int(prev_streak) >= 2)
    if (q_ts - prev_first_ts) >= min_gap_s:
        return (float(prev_first_ts), float(q_ts), max(2, int(prev_streak) + 1), True)
    return (float(prev_first_ts), float(q_ts), 1, False)


def record_strength(history, code, day, ts, price, strength, source, is_session_close=False):
    """每根三分钟只计一次承接，保留阶段变化及日摘要；不保留无限 tick。"""
    rows = history.setdefault(code, [])
    row = next((r for r in rows if r["trade_date"] == day), None)
    if row is None:
        row = dict(trade_date=day, first_ts=ts, last_ts=0.0, source=source,
                   first_qualified_ts=0.0, supported_bars=0, supported_buckets=[], peak_score=0.0, changes=[],
                   open_low_intraday_confirmed=False, open_low_latest_held=False,
                   open_low_verified=False, open_low_proxy=False,
                   open_low_close_held=None, open_low_close_ts=0.0)
        rows.append(row)
        rows.sort(key=lambda r: r["trade_date"])
        del rows[:-10]
    if ts <= row["last_ts"]:
        return
    # 形态确认和收盘状态必须来自同一证据质量，不能将实时与分钟代理拼接。
    quality = "verified" if strength.get("open_low_verified") is True else (
        "proxy" if strength.get("open_low_proxy") is True else "unverified")
    buckets = row.get("open_low_by_quality")
    if not open_low_history_trusted(row):
        buckets = row["open_low_by_quality"] = {}
    identity = strength.get("open_low_source_identity") or [source]
    key = f"{quality}:v2:{json.dumps(identity, ensure_ascii=True, separators=(',', ':'))}"
    evidence = buckets.setdefault(key, {})
    evidence["confirmed"] = bool(evidence.get("confirmed") or strength.get("open_low_vwap_confirmed"))
    if is_session_close is True:
        evidence["close_held"] = bool(strength.get("open_approx_low") and strength.get("real_vwap_supported"))
        evidence["close_ts"] = float(ts)
    score = float(strength.get("score") or 0)
    stage = strength.get("stage", "NONE")
    if strength.get("qualified") and not row["first_qualified_ts"]:
        row["first_qualified_ts"] = ts
    if strength.get("vwap_supported"):
        supported_buckets = row.setdefault("supported_buckets", [])
        bucket = int(ts // 180)
        if bucket not in supported_buckets:
            supported_buckets.append(bucket)
        row["supported_bars"] = len(supported_buckets)
    if stage != row.get("stage"):
        row["changes"].append(dict(ts=ts, stage=stage, score=score))
        del row["changes"][:-24]
    row["sources"] = sorted(set(row.get("sources", [row["source"]])) | {source})
    row.update(last_ts=ts, last_price=price, stage=stage, score=score, source=source,
               qualified=bool(strength.get("qualified")),
               peak_score=max(row["peak_score"], score),
               strength=_compact_strength(strength))
    row["open_low_latest_held"] = bool(
        strength.get("open_approx_low") and strength.get("real_vwap_supported")
    )
    buckets = row["open_low_by_quality"]
    selected = _select_open_low_bucket(buckets)
    selected_evidence = buckets.get(selected, {})
    row["open_low_verified"] = bool(selected and selected.split(":", 1)[0] == "verified")
    row["open_low_proxy"] = bool(selected and selected.split(":", 1)[0] == "proxy")
    row["open_low_intraday_confirmed"] = bool(selected_evidence.get("confirmed"))
    row["open_low_close_held"] = selected_evidence.get("close_held")
    row["open_low_close_ts"] = float(selected_evidence.get("close_ts") or 0.0)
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
    # 合并同质量证据；无法追溯的混源旧记录不参与形态确认。
    by_quality = {}
    for row in (old, new):
        buckets = row.get("open_low_by_quality") if open_low_history_trusted(row) else {}
        for quality, evidence in buckets.items():
            target = by_quality.setdefault(quality, {})
            target["confirmed"] = bool(target.get("confirmed") or evidence.get("confirmed"))
            if float(evidence.get("close_ts") or 0) > float(target.get("close_ts") or 0):
                target.update(close_held=evidence.get("close_held"), close_ts=evidence["close_ts"])
    merged["open_low_by_quality"] = by_quality
    selected = _select_open_low_bucket(by_quality)
    evidence = by_quality.get(selected, {})
    merged["open_low_intraday_confirmed"] = bool(evidence.get("confirmed"))
    merged["open_low_verified"] = bool(selected and selected.split(":", 1)[0] == "verified")
    merged["open_low_proxy"] = bool(selected and selected.split(":", 1)[0] == "proxy")
    merged["open_low_latest_held"] = bool(latest.get("open_low_latest_held", False))
    merged["open_low_close_held"] = evidence.get("close_held")
    merged["open_low_close_ts"] = float(evidence.get("close_ts") or 0.0)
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
            bar_times = series.get("bar_time", series["ts"])
            valid_indices = [
                i for i, ts in enumerate(series["ts"])
                if float(ts) <= asof_ts
                and all(
                    math.isfinite(float(series[col][i])) and float(series[col][i]) > 0
                    for col in ("close", "cum_vol", "vwap")
                )
            ]
            day_open = 0.0
            if valid_indices:
                first_valid_idx = valid_indices[0]
                lt0 = time.localtime(float(bar_times[first_valid_idx]))
                hm0 = lt0.tm_hour * 60 + lt0.tm_min
                if 570 <= hm0 <= 573:
                    cand_open = float(series["open"][first_valid_idx])
                    if math.isfinite(cand_open) and cand_open > 0.0:
                        day_open = cand_open
            last_valid_idx = valid_indices[-1] if valid_indices else -1
            asof_lt = time.localtime(float(asof_ts))
            asof_hm = asof_lt.tm_hour * 60 + asof_lt.tm_min
            ol_first_ts, ol_last_ts, ol_streak = 0.0, 0.0, 0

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
                if day_open > 0.0:
                    quote.update(
                        open=day_open,
                        open_low_verified=False,
                        open_low_proxy=True,
                        open_source="minute_cache_first_bar_proxy",
                        vwap_source="minute_tp_vwap_proxy",
                    )
                else:
                    quote.update(
                        open_low_verified=False,
                        open_low_proxy=False,
                    )
                from ats.fusion.local_turnover import advance
                local = advance(local, quote, float(ts))
                strength = build_structure_strength(quote, daily, ref)
                ol_first_ts, ol_last_ts, ol_streak, ol_confirmed = advance_open_low_streak(
                    ol_first_ts, ol_last_ts, ol_streak, float(ts),
                    bool(strength.get("open_low_vwap_frame")),
                )
                strength["open_low_vwap_confirmed"] = bool(ol_confirmed)
                strength["local_turnover"] = {k: v for k, v in local.items() if k != "points"}
                diagnostics["bars"] += 1
                bt_lt = time.localtime(float(bar_times[i]))
                bt_hm = bt_lt.tm_hour * 60 + bt_lt.tm_min
                is_session_close = bool(
                    i == last_valid_idx
                    and bt_hm >= 897
                    and float(ts) <= asof_ts
                    and (trade_day < day or asof_hm >= 900)
                )
                # 从首次真实结构证据开始记录；失效后的轨迹也保留。
                if strength["qualified"] or strength.get("open_low_vwap_confirmed") or code in history:
                    record_strength(history, code, trade_day, float(ts), px, strength,
                                    "minute_cache_published_proxy", is_session_close=is_session_close)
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
