"""热榜独立观察报价通道，复用Sina只读快照与历史同分钟成交量；不触发交易扫描。"""
from __future__ import annotations

from bisect import bisect_right
from math import isfinite
import numpy as np
import pandas as pd
from collections import deque


def refresh_interval(trading=True):
    from JohnsonUtil import commonTips as cct
    try:
        base = float(cct.duration_sleep_time)
        if not np.isfinite(base) or base <= 0:
            raise ValueError("invalid TK interval")
        return max(.1, min(10.0 if trading else 60.0, base))
    except (TypeError, ValueError, AttributeError):
        return 10.0 if trading else 60.0


def verified_daily_mean(daily):
    value = daily.get("vol_ma5")
    return value if daily.get("vwap_prev9_volume", 0) > 0 and value and np.isfinite(value) and value > 0 else None


def volume_profiles(replay, day, limit=5):
    days = [d for d in replay.days() if d < day][-limit:]
    profiles = {}
    read_day = getattr(replay, "_read_day_volume", None) or getattr(replay, "_read_day", replay._slice_day)
    for code in replay.cache:
        rows = []
        for previous in days:
            series = read_day(code, previous)
            if series is None:
                continue
            sample = _volume_profile(series)
            if sample is not None:
                rows.append(sample)
        if rows:
            profiles[code] = rows
    return profiles, days


def _volume_profile(series):
    volume = series["cum_vol"]
    if not (np.isfinite(volume).all() and (volume >= 0).all() and (np.diff(volume) >= 0).all()):
        return None
    # Use publication time, never the opening timestamp of an unfinished bar.
    seconds = (series["ts"] + 8 * 3600) % 86400
    positive = volume > 0
    if positive.any():
        return seconds[positive], volume[positive]
    return None


def same_clock_ratios(profiles, code, timestamps, volumes, daily_mean=None):
    timestamps, volumes = np.asarray(timestamps, dtype="float64"), np.asarray(volumes, dtype="float64")
    seconds = (timestamps + 8 * 3600) % 86400
    total, count = np.zeros_like(volumes), np.zeros_like(volumes)
    for historical_seconds, cumulative in profiles.get(code, []):
        positions = np.searchsorted(historical_seconds, seconds, side="right") - 1
        valid = (positions >= 0) & np.isfinite(timestamps) & (timestamps > 0)
        total[valid] += cumulative[positions[valid]]
        count[valid] += 1
    mean = np.divide(total, count, out=np.zeros_like(total), where=count > 0)
    # 历史分钟覆盖不全时复用昨日以前的5日均量，按真实交易时长比较；不是默认量比。
    if daily_mean is not None and np.isfinite(daily_mean) and daily_mean > 0:
        elapsed = (np.clip((seconds - 9.5 * 3600) / 60, 0, 120)
                   + np.clip((seconds - 13 * 3600) / 60, 0, 120))
        mean = np.where(mean > 0, mean, daily_mean * elapsed / 240)
    return np.divide(volumes, mean, out=np.full_like(volumes, np.nan),
                     where=(mean > 0) & np.isfinite(volumes) & (volumes > 0))


def _same_clock_ratio(profiles, code, ts, volume, daily_mean):
    """Scalar live quote; replay still uses the array implementation for whole days."""
    if not (isfinite(ts) and ts > 0 and isfinite(volume) and volume > 0):
        return float("nan")
    second = (ts + 8 * 3600) % 86400
    total, count = 0.0, 0
    for seconds, cumulative in profiles.get(code, ()):
        i = bisect_right(seconds, second) - 1
        if i >= 0:
            total += cumulative[i]
            count += 1
    mean = total / count if count else 0.0
    if not (mean > 0) and daily_mean is not None and isfinite(daily_mean) and daily_mean > 0:
        elapsed = min(120, max(0, (second - 34200) / 60)) + min(120, max(0, (second - 46800) / 60))
        mean = daily_mean * elapsed / 240
    return volume / mean if mean > 0 else float("nan")


def native_volume_references(replay, day):
    """复用已发布的原生bar作短窗均量参考，当前日未来bar仍在查询时截断。"""
    days = [d for d in replay.days() if d <= day][-5:]
    references = {}
    for code in replay.cache:
        pieces = [replay._slice_day(code, d) for d in days]
        pieces = [p for p in pieces if p is not None]
        if pieces:
            timestamps = np.concatenate([p["ts"] for p in pieces])
            volumes = np.concatenate([p["volume"] for p in pieces])
            valid = np.isfinite(timestamps) & np.isfinite(volumes) & (volumes >= 0)
            references[code] = timestamps[valid], volumes[valid]
    return references


def _observer_volume_inputs(replay, day):
    """Read each code/day once; retain only inputs consumed by the live observer."""
    all_days = replay.days()
    profile_days = [d for d in all_days if d < day][-5:]
    native_days = [d for d in all_days if d <= day][-5:]
    needed = sorted(set(profile_days) | set(native_days))
    profiles, references = {}, {}
    read_day = getattr(replay, "_read_day_volume", None) or getattr(replay, "_read_day", replay._slice_day)
    for code in replay.cache:
        samples, times, volumes = [], [], []
        for d in needed:
            series = read_day(code, d)
            if series is None:
                continue
            if d in profile_days:
                sample = _volume_profile(series)
                if sample is not None:
                    samples.append(sample)
            if d in native_days:
                valid = np.isfinite(series["ts"]) & np.isfinite(series["volume"]) & (series["volume"] >= 0)
                times.append(series["ts"][valid])
                volumes.append(series["volume"][valid])
        if samples:
            profiles[code] = samples
        if times:
            references[code] = np.concatenate(times), np.concatenate(volumes)
    return profiles, profile_days, references


def restore_volume_state(state, references, day, now):
    from ats.fusion.adapter import today_str
    if state is None or state.current_trade_date != day:
        return {}
    for code, values in state.quote_volume_references.items():
        times, quantities = np.asarray(values[0]), np.asarray(values[1])
        valid = np.isfinite(times) & np.isfinite(quantities) & (times <= now) & (quantities >= 0)
        if valid.any():
            references[code] = times[valid][-20:], quantities[valid][-20:]
    samples = {}
    for code, rows in state.quote_volume_windows.items():
        points = [(float(ts), float(volume)) for ts, volume in rows
                  if np.isfinite(ts) and np.isfinite(volume) and volume >= 0
                  and 0 <= now - ts <= 180 and today_str(ts) == day]
        if points:
            samples[code] = deque(sorted(points))
    return samples


def live_native_ratio(references, samples, code, ts, cumulative):
    """用真实累计量差构造最近三分钟量，不外推完整bar、不用默认1补缺失。"""
    if not (np.isfinite(ts) and np.isfinite(cumulative) and cumulative > 0):
        return float("nan")
    window = samples.setdefault(code, deque())
    if window and (ts < window[-1][0] or ts - window[-1][0] > 60 or cumulative < window[-1][1]
                   or int((ts + 28800) // 86400) != int((window[-1][0] + 28800) // 86400)):
        window.clear()
    if (len(window) > 1 and int(ts // 180) > int(window[-1][0] // 180)
            and window[-1][0] - window[0][0] >= 180):
        completed_ts = window[-1][0]
        completed_volume = window[-1][1] - window[0][1]
        previous = references.get(code)
        if previous is None:
            references[code] = (np.array([completed_ts]), np.array([completed_volume]))
        elif not len(previous[0]) or completed_ts > previous[0][-1]:
            references[code] = (np.append(previous[0], completed_ts)[-20:],
                                np.append(previous[1], completed_volume)[-20:])
    if not window or ts > window[-1][0]:
        window.append((ts, cumulative))
    while len(window) > 1 and window[1][0] <= ts - 180:
        window.popleft()
    if len(window) < 2 or code not in references:
        return float("nan")
    times, quantities = references[code]
    # 参考bar必须在本次量差窗口开始前已发布，不能把当前放量也混入分母。
    end = int(np.searchsorted(times, window[0][0], side="right"))
    recent = quantities[max(0, end - 20):end]
    mean = float(np.mean(recent)) if len(recent) else 0.0
    return (cumulative - window[0][1]) / mean if mean > 0 else float("nan")


def prepare_frame(raw, profiles, daily_means=None, native_references=None, samples=None,
                  use_same_clock=False):
    required = {"volume", "ticktime", "llastp"}
    if not required.issubset(raw.columns) or not ({"trade", "close"} & set(raw.columns)):
        raise ValueError("raw observer quote lacks volume/ticktime/previous close/price")
    frame = raw.copy() if raw.index.is_unique else raw.loc[~raw.index.duplicated(keep="last")].copy()
    price = pd.to_numeric(frame.get("close", frame.get("trade")), errors="coerce")
    if "trade" in frame:
        price = price.where(price > 0, pd.to_numeric(frame["trade"], errors="coerce"))
    frame["trade"] = price
    previous = pd.to_numeric(frame["llastp"], errors="coerce")
    frame["percent"] = (price / previous.where(previous > 0) - 1) * 100
    volume = pd.to_numeric(frame.get("volume"), errors="coerce")
    frame["vol"] = volume  # 原始Sina volume为真实股数，覆盖缓存里可能残留的空vol占位。
    ticks = pd.to_datetime(frame.get("ticktime"), errors="coerce")
    ratios, historical_ratios = [], []
    for (idx, current_volume), tick in zip(volume.items(), ticks):
        ts = tick.to_pydatetime().timestamp() if pd.notna(tick) else float("nan")
        code = str(idx).split(".")[0].zfill(6)
        historical = _same_clock_ratio(profiles, code, ts, current_volume, (daily_means or {}).get(code))
        historical_ratios.append(historical)
        ratios.append(historical if use_same_clock else live_native_ratio(
            native_references if native_references is not None else {},
            samples if samples is not None else {}, code, ts, current_volume))
    frame["vol_ratio"] = ratios
    frame["history_volume_ratio"] = historical_ratios
    frame.attrs["volume_warmup_count"] = int(frame["vol_ratio"].isna().sum())
    frame.attrs.update(volume_unit="shares", vol_unit="shares",
                       volume_ratio_source=("historical_same_clock_or_verified_daily_elapsed" if use_same_clock
                                            else "live_native_volume_increment"),
                       quote_source="sina_observer_readonly")
    if not use_same_clock:
        frame.attrs["native_volume_samples"] = samples or {}
        frame.attrs["native_volume_references"] = native_references or {}
    return frame


def run_observer(shadow, stop_event, interval=10.0):
    import logging
    import time
    from JohnsonUtil import commonTips as cct
    from JSONData.sina_data import Sina
    from ats.fusion.adapter import today_str
    from ats.fusion.replay import DayReplay
    from ats.fusion.context import get_daily_context
    from ats.fusion.selection_evidence import SelectionEvidence, evidence_directory

    logger = logging.getLogger(__name__)
    collector = None
    selection = SelectionEvidence()
    from ats.fusion.posthoc_evidence import PosthocCache
    posthoc = PosthocCache()
    profiles, profile_day, days, daily_means, references, samples = {}, "", [], {}, {}, {}
    last_error = 0.0
    last_signature = None
    while not stop_event.is_set():
        try:
            if cct.get_trade_date_status() and cct.get_work_time_duration():
                if collector is None:
                    collector = Sina(readonly=True)
                    collector._snapshot_only = True
                collector.sina_limit_time = min(interval, refresh_interval(True))
                day = today_str()
                if day != profile_day:
                    replay = DayReplay()
                    if replay.cache:
                        profiles, days, references = _observer_volume_inputs(replay, day)
                        from ats.fusion.hot_pool import load_hot_pool_state
                        samples = restore_volume_state(load_hot_pool_state(day, shadow._log_dir),
                                                       references, day, time.time())
                        context = get_daily_context()
                        if context.ok:
                            daily_means = {code: verified_daily_mean(context.asof(code, day)) for code in replay.cache}
                        profile_day = day
                    del replay
                raw = collector.all
                if raw is not None and not raw.empty:
                    columns = [k for k in ("ticktime", "trade", "close", "volume", "turnover", "amount") if k in raw]
                    signature = (day, len(raw), int(pd.util.hash_pandas_object(raw[columns], index=True).sum()))
                    if signature == last_signature:
                        raw = None
                    else:
                        last_signature = signature
                if raw is not None and not raw.empty and not stop_event.is_set():
                    frame = prepare_frame(raw, profiles, daily_means, references, samples)
                    frame.attrs["volume_reference_days"] = days
                    now = time.time()
                    posthoc.refresh(evidence_directory(), now)
                    selection.refresh(evidence_directory(), now)
                    frame.attrs["selection_evidence"] = {str(code): selection.view(str(code), now)
                                                         for code in frame.index}
                    frame.attrs["selection_diagnostics"] = dict(selection.diagnostics)
                    shadow.step_hot_pool(frame, now)
        except Exception:
            if time.monotonic() - last_error >= 60:
                logger.warning("[HotPoolFeed] 独立观察报价读取失败，保留历史并等待重试", exc_info=True)
                last_error = time.monotonic()
        stop_event.wait(min(interval, refresh_interval(cct.get_work_time_duration())))
