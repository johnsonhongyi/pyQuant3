# -*- coding: utf-8 -*-
"""从影子记录重建跨日信号观察；不推断真实成交或未记录行情。"""
from datetime import datetime, timedelta
import math
from ats.fusion.source_identity import is_replay_record
from ats.fusion.observation import observation_reason


_OBSERVATION_PATTERNS = {"逆势收复启动", "逆势收复持稳"}


def _local_day_bounds(day):
    start = datetime.strptime(day, "%Y-%m-%d")
    if start.strftime("%Y-%m-%d") != day:
        raise ValueError("Invalid trading date")
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def build_cross_day(series_by_day, asof_day, allow_replay=False):
    days = ((day, series_by_day[day]) for day in sorted(d for d in series_by_day if d <= asof_day))
    return sorted(_summarize_days(days, asof_day, allow_replay), key=lambda x: x["last_ts"], reverse=True)


def _summarize_days(days, asof_day, allow_replay=False, history=(), should_cancel=None,
                    *, first_observations=None):
    """Fold chronological days; inherited, finalized timeline entries are read-only."""
    from concurrent.futures import CancelledError
    from ats.fusion.shadow_io import PackedShadowRecord
    first_only = first_observations is not None
    states = first_observations if first_only else {
        r["code"]: dict(r, days=list(r["days"]), timeline=list(r["timeline"])) for r in history}
    for day, by_code in days:
        try:
            day_start, day_end = _local_day_bounds(day)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        rows = row = valid_rows = None
        for code, rows in by_code.items():
            if should_cancel and should_cancel():
                raise CancelledError()
            valid_rows = []
            for row in rows:
                try:
                    ts = float(row.get("ts") or 0)
                    if ts > 0 and day_start <= ts < day_end:
                        valid_rows.append((ts, row))
                except (TypeError, ValueError, OverflowError, AttributeError):
                    continue
            for ts, row in sorted(valid_rows, key=lambda item: item[0]):
                if isinstance(row, PackedShadowRecord):
                    row = row.decode()
                is_replay = is_replay_record(row)
                if is_replay != allow_replay:
                    continue
                if row.get("trade_date") and str(row["trade_date"])[:10] != day:
                    continue
                fusion = row.get("fusion") or {}
                try:
                    price = float(row.get("price") or 0)
                    tier = int(fusion.get("tier") or 0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(price) or price <= 0:
                    continue
                state = states.get(code)
                # 常驻记录已剥离证据与跟踪明细，改用精简时保留的派生值判定。
                strategy_observation = row.get("_evidence_reason") or observation_reason(
                    row.get("_observation_input", row.get("observation_evidence"))
                )
                price_only = row.get("price_only")
                veto = fusion.get("veto_reason")
                if state is None:
                    if price_only:
                        continue
                    observing = strategy_observation or (_OBSERVATION_PATTERNS & set(row.get("patterns") or []))
                    if not observing and (tier < 2 or veto):
                        continue
                    state = {"code": code, "name": str(row.get("name") or ""),
                             "first_day": day, "first_ts": ts, "reference": price}
                    if not first_only:
                        state.update(days=[], timeline=[], high=price, low=price)
                    states[code] = state
                if not price_only:
                    tracking = row.get("track") or row.get("tracker") or {}
                    stage = row.get("_track_stage") or tracking.get("stage")
                    patterns = row.get("patterns") or []
                    if first_only:
                        # Keep the legacy validation of malformed fields, including rows
                        # after the first observation, without constructing display status.
                        if not stage and not veto and not isinstance(patterns, (str, dict)):
                            if not isinstance(patterns, list) or any(
                                isinstance(pattern, (dict, list)) for pattern in patterns
                            ):
                                set(patterns)
                        continue
                    signal_status = (stage or (
                        "信号被否决" if veto else
                        "仍有观察证据" if _OBSERVATION_PATTERNS & set(patterns)
                        else "无收复证据"))
                    if strategy_observation and tier < 2:
                        signal_status = strategy_observation + ("（梯度仍否决）" if veto else "（非执行）")
                if first_only:
                    continue
                if day not in state["days"]:
                    state["days"].append(day)
                    state["timeline"].append({"day": day, "first_ts": ts, "last_ts": ts,
                                              "first_price": price, "last_price": price,
                                              "high": price, "low": price, "records": 0, "signal_records": 0})
                daily = state["timeline"][-1]
                daily.update(last_ts=ts, last_price=price, high=max(daily["high"], price),
                             low=min(daily["low"], price), records=daily["records"] + 1)
                if price_only:
                    daily["price_source"] = "分钟缓存采样"
                else:
                    daily["signal_records"] += 1
                    evidence = row.get("observation_evidence")
                    if isinstance(evidence, dict):
                        daily["observation_evidence"] = evidence
                        daily.pop("_observation_record", None)
                    elif row.get("_has_observation_evidence"):
                        daily["_observation_record"] = row
                state["high"], state["low"] = max(state["high"], price), min(state["low"], price)
                if price_only:
                    if not daily["signal_records"]:
                        state["signal_status"] = "仅行情采样，当日信号未知"
                else:
                    state["signal_status"] = daily["signal_status"] = signal_status
                    daily["tier"] = tier
                visible_tier = (state.get("tier") if daily["signal_records"] else None) if price_only else tier
                state.update(last_day=day, last_ts=ts, last_price=price, tier=visible_tier,
                             status=("所选日仅行情采样" if price_only and not daily["signal_records"] else "所选日有记录") if day == asof_day else "所选日无记录")
        del by_code, rows, row, valid_rows
    if first_only:
        return
    result = list(states.values())
    for state in result:
        state["return_pct"] = (state["last_price"] / state["reference"] - 1) * 100
        state["mfe_pct"] = (state["high"] / state["reference"] - 1) * 100
        state["mae_pct"] = (state["low"] / state["reference"] - 1) * 100
        for daily in state["timeline"]:
            if "return_pct" in daily:
                continue  # Prior days already have finalized evidence and returns.
            pending = daily.pop("_observation_record", None)
            if pending is not None:
                from ats.fusion.shadow_io import hydrate
                evidence = hydrate(dict(pending)).get("observation_evidence")
                if isinstance(evidence, dict):
                    daily["observation_evidence"] = evidence
            daily["return_pct"] = (daily["last_price"] / state["reference"] - 1) * 100
    return result
