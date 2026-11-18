# -*- coding: utf-8 -*-
"""只读隔离回放档案，按兼容配置重建跨日观察；不写入生产影子流。"""
from collections import defaultdict
from concurrent.futures import CancelledError
from copy import deepcopy
from datetime import datetime
import gzip
import math
import os
from pathlib import Path
import time
import zlib

import numpy as np

from ats.fusion.cross_day import _local_day_bounds, _summarize_days
from ats.fusion.replay_archive import ReplayArchiveReader
from ats.fusion.shadow_io import file_signature
from sys_utils import safe_resolve_path


def _manifest(directory, should_cancel=None):
    try:
        path = Path(directory) / "manifest.json"
        with path.open(encoding="utf-8-sig") as stream:
            reader = ReplayArchiveReader(stream, should_cancel)

            def completed(reader):
                if reader.peek() != "[":
                    reader.discard()
                    return None
                return list(reader.elements(lambda item: item.select({"day": None, "file": None})))

            data = reader.select({"status": None, "days": None, "auto_close_day": None,
                                  "config_fingerprint": None, "engine_fingerprint": None,
                                  "config": None, "completed": completed})
            if reader.peek():
                return None
        if data.get("status") != "complete" or not isinstance(data.get("completed"), list):
            return None
        # Keep only lookup metadata. The per-day reports may contain full focus traces.
        return {
            "days": data.get("days"),
            "auto_close_day": data.get("auto_close_day"),
            "config_fingerprint": data.get("config_fingerprint"),
            "engine_fingerprint": data.get("engine_fingerprint"),
            "config": data.get("config"),
            "completed": [{"day": entry.get("day"), "file": entry.get("file")}
                          for entry in data["completed"] if isinstance(entry, dict)],
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _read_archive(path, day, today, now, should_cancel):
    day_start, day_end = _local_day_bounds(day)
    future = False

    def records(reader):
        nonlocal future
        if reader.peek() != "[":
            reader.discard()
            return None
        grouped, evidence_rows, bad = defaultdict(list), {}, 0
        for row in reader.elements():
            if not isinstance(row, dict) or not row.get("code"):
                bad += 1
                continue
            code = str(row["code"]).split(".")[0].zfill(6)
            try:
                ts, price = float(row.get("ts") or 0), float(row.get("entry") or 0)
                if not code.isdigit() or len(code) != 6 or not math.isfinite(ts) or not math.isfinite(price) or ts <= 0 or price <= 0:
                    raise ValueError("invalid record")
                if day > today or (day == today and ts > now):
                    future = True
                    bad += 1
                    continue
            except (ValueError, TypeError, OverflowError):
                bad += 1
                continue
            projected = {"code": code, "name": row.get("name") or "", "ts": ts,
                "price": price, "trade_date": day, "source": "replay_archive",
                "patterns": row.get("patterns") or [], "track": {"stage": row.get("track_stage") or ""},
                "fusion": {"tier": row.get("tier"), "veto_reason": row.get("veto") or ""}}
            evidence = row.get("observation_evidence")
            if isinstance(evidence, dict):
                projected["_observation_input"] = {field: evidence[field] for field in
                    ("role", "freshness", "early_signals", "vwap") if field in evidence}
                previous = evidence_rows.get(code)
                if day_start <= ts < day_end and (previous is None or ts >= previous["ts"]):
                    try:
                        int(row.get("tier") or 0)
                    except (TypeError, ValueError, OverflowError):
                        pass
                    else:
                        if previous is not None:
                            del previous["observation_evidence"]
                        projected["observation_evidence"] = evidence
                        evidence_rows[code] = projected
            grouped[code].append(projected)
        return grouped, bad

    with gzip.open(path, "rt", encoding="utf-8") as stream:
        reader = ReplayArchiveReader(stream, should_cancel)
        data = reader.select({"summary": {"previous_observations": {"gap": None}},
                              "result": {"day": None, "records": records,
                                         "meta": {"records_truncated": None}}})
        if reader.peek():
            raise ValueError("回放档案末尾存在额外 JSON 数据")
    result = data.get("result") or {}
    if result.get("day") != day or result.get("records") is None:
        raise ValueError("回放日期或记录无效")
    grouped, bad = result["records"]
    errors = []
    if (result.get("meta") or {}).get("records_truncated"):
        errors.append("{}：回放记录被截断".format(day))
    gap = ((data.get("summary") or {}).get("previous_observations") or {}).get("gap")
    if gap:
        errors.append("{}：{}".format(day, gap))
    if bad:
        errors.append("{}：{}条回放记录无效".format(day, bad))
    return grouped, errors, future


def _price_samples(day, latest_signals, states, minute_cache, now, today, should_cancel):
    from ats.fusion.replay import MINUTE_PUBLICATION_LAG, day_bounds
    try:
        start, end = day_bounds(day)
    except (ValueError, TypeError, OverflowError, OSError):
        return
    cutoff = min(start + 15 * 3600, now) if day == today else start + 15 * 3600
    for code, state in states.items():
        if should_cancel and should_cancel():
            raise CancelledError()
        if day < state["first_day"]:
            continue
        bars = minute_cache.get(code)
        if bars is None or len(bars) < 2:
            continue
        try:
            times = bars["time"]
            available = times[1:].astype("int64", copy=False) + MINUTE_PUBLICATION_LAG
            mask = ((times[:-1] >= start) & (times[:-1] < end) & (times[1:] < end)
                    & (available <= cutoff) & (available >= state["first_ts"]))
            indices = np.flatnonzero(mask)
            if not len(indices):
                continue
            i = int(indices[-1])
            ts, price = int(available[i]), float(bars["close"][i])
            if not math.isfinite(price) or price <= 0:
                continue
            if ts > latest_signals.get(code, 0.0):
                yield code, ts, price
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            continue


def _follow_with_prices(rows, asof_day, price_days, latest, minute_cache, now, today, should_cancel):
    if not price_days:
        return
    states = {row["code"]: row for row in rows}
    timelines = {code: {d["day"]: d for d in row["timeline"]} for code, row in states.items()}
    changed = set()
    for day in sorted(price_days):
        samples = _price_samples(day, latest.get(day, {}), states, minute_cache, now, today, should_cancel)
        try:
            day_start, day_end = _local_day_bounds(day)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        for code, ts, price in samples:
            if not day_start <= ts < day_end:
                continue
            changed.add(code)
            row = states[code]
            daily = timelines[code].get(day)
            if daily is None:
                daily = {"day": day, "first_ts": ts, "first_price": price, "high": price, "low": price,
                         "records": 0, "signal_records": 0}
                timelines[code][day] = daily
            daily.update(last_ts=ts, last_price=price, high=max(daily["high"], price),
                         low=min(daily["low"], price), records=daily["records"] + 1,
                         price_source="分钟缓存采样", return_pct=(price / row["reference"] - 1) * 100)
            row["high"], row["low"] = max(row["high"], price), min(row["low"], price)
    for code in changed:
        row = states[code]
        row["days"] = sorted(timelines[code])
        row["timeline"] = [timelines[code][day] for day in row["days"]]
        last = row["timeline"][-1]
        sampled = not last["signal_records"]
        row.update(last_day=last["day"], last_ts=last["last_ts"], last_price=last["last_price"],
                   tier=last.get("tier"), return_pct=last["return_pct"],
                   mfe_pct=(row["high"] / row["reference"] - 1) * 100,
                   mae_pct=(row["low"] / row["reference"] - 1) * 100,
                   signal_status="仅行情采样，当日信号未知" if sampled else last["signal_status"],
                   status=(("所选日仅行情采样" if sampled else "所选日有记录")
                           if last["day"] == asof_day else "所选日无记录"))


def read_replay_follow(roots, asof_day, preferred_run="", price_days=(), minute_cache=None, now_ts=None,
                       should_cancel=None, *, cache=None):
    """按最新/指定批次配置，合并各日最新兼容档案，保留来源与坏文件提示。"""
    now = float(now_ts if now_ts is not None else time.time())
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    directories = []
    if preferred_run:
        directories.append(Path(preferred_run))
    for root in roots:
        try:
            directories.extend(p for p in Path(root).iterdir() if p.is_dir())
        except OSError:
            continue
    seen, runs, manifests = set(), [], {}
    cached_manifests = cache.get("manifests", {}) if cache is not None else {}
    for directory in directories:
        if should_cancel and should_cancel():
            return {"rows": [], "status": "cancelled", "sources": {}, "errors": []}
        try:
            resolved = safe_resolve_path(directory)
            if resolved in seen:
                continue
            seen.add(resolved)
            sig = file_signature((resolved / "manifest.json",))
            old = cached_manifests.get(resolved)
            data = old[1] if old and old[0] == sig else _manifest(resolved, should_cancel)
            if data is not None:
                manifests[resolved] = (sig, data)
            if data and any(str(e.get("day") or "") <= asof_day for e in data["completed"] if isinstance(e, dict)):
                runs.append((resolved, data, sig[0][2]))
        except CancelledError:
            return {"rows": [], "status": "cancelled", "sources": {}, "errors": []}
        except (OSError, TypeError, ValueError):
            continue
    if cache is not None:
        cache["manifests"] = manifests
    if not runs:
        if cache is not None:
            cache.pop("archives", None)
        return {"rows": [], "status": "unavailable", "sources": {}, "errors": []}
    preferred = str(safe_resolve_path(preferred_run)) if preferred_run else ""
    runs.sort(key=lambda x: (str(x[0]) == preferred, x[2]), reverse=True)
    selected_run, chosen, _ = runs[0]
    fingerprint = chosen.get("config_fingerprint")
    engine = chosen.get("engine_fingerprint")
    compatible = [run for run in runs if run[0] == selected_run or (fingerprint and engine
                  and run[1].get("config_fingerprint") == fingerprint and run[1].get("engine_fingerprint") == engine)]
    replaced_days = set(chosen.get("days") or [entry.get("day") for entry in chosen["completed"]
                                              if isinstance(entry, dict)])
    files = {}
    for directory, manifest, mtime in compatible:
        for entry in manifest["completed"]:
            if not isinstance(entry, dict):
                continue
            day, name = str(entry.get("day") or ""), str(entry.get("file") or "")
            if len(day) != 10 or day > asof_day or name != day + ".json.gz":
                continue
            # 所选批次覆盖日期绝不借用其他批次；空结果也代表本次重算结果。
            if directory != selected_run and day in replaced_days:
                continue
            if day not in files or mtime > files[day][1]:
                files[day] = (directory / name, mtime)
    errors, sources, latest = [], {}, {}
    price_days = {day for day in price_days if day <= asof_day and day <= today} if minute_cache else set()
    cutoff_sensitive = any(day >= today for day in files)
    archive_paths = tuple(path for _, (path, _) in sorted(files.items()))
    try:
        signature = file_signature(archive_paths)
    except OSError:
        signature = None
    archives_key = (asof_day, today if cutoff_sensitive else None, selected_run,
                    tuple((path, manifests[path][0]) for path, _, _ in compatible), signature)
    pending_rows = False

    def groups():
        nonlocal pending_rows
        for day, (path, _) in sorted(files.items()):
            if should_cancel and should_cancel():
                raise CancelledError()
            try:
                grouped, warnings, future = _read_archive(path, day, today, now, should_cancel)
                pending_rows |= future
                latest[day] = {code: max(r["ts"] for r in records) for code, records in grouped.items()}
                errors.extend(warnings)
                sources[day] = str(path)
            except (OSError, EOFError, ValueError, TypeError, AttributeError, OverflowError, zlib.error) as exc:
                errors.append("{}：{}".format(day, exc))
                continue
            yield day, grouped
            del grouped

    try:
        archived = cache.get("archives") if cache is not None else None
        if archived and archived[0] == archives_key and (archived[1] is None or archived[1] <= now):
            _, _, rows, latest, sources, errors = archived
        else:
            if cache is not None:
                cache.pop("archives", None)
            rows = _summarize_days(groups(), asof_day, allow_replay=True, should_cancel=should_cancel)
            if cache is not None and signature is not None and not pending_rows and len(sources) == len(files):
                try:
                    if file_signature(archive_paths) == signature:
                        first_days = {row["code"]: row["first_day"] for row in rows}
                        for day, timestamps in latest.items():
                            latest[day] = {code: ts for code, ts in timestamps.items()
                                           if code in first_days and first_days[code] <= day}
                        cache["archives"] = (archives_key, now if cutoff_sensitive else None,
                                             rows, latest, sources, errors)
                except OSError:
                    pass
        if should_cancel and should_cancel():
            raise CancelledError()
        if cache is not None:
            rows, sources, errors = deepcopy(rows), dict(sources), list(errors)
        _follow_with_prices(rows, asof_day, price_days, latest, minute_cache, now, today, should_cancel)
    except CancelledError:
        return {"rows": [], "status": "cancelled", "sources": {}, "errors": []}
    rows.sort(key=lambda row: row["last_ts"], reverse=True)
    config = chosen.get("config") if isinstance(chosen.get("config"), dict) else {}
    uses_production = config.get("use_production_history")
    independent = (uses_production is False and config.get("persist_context") is False
                   and not config.get("state_path")
                   and os.path.normcase(str(config.get("market_path") or "")) == os.path.normcase(os.devnull))
    return {"rows": rows, "status": "ready" if sources else "unavailable", "sources": sources,
            "errors": errors, "run_dir": str(selected_run), "config_fingerprint": fingerprint,
            "engine_fingerprint": engine,
            "independent": independent,
            "production_history": uses_production,
            "compatibility_note": "旧档案缺少版本指纹，仅展示所选批次" if not engine else "仅合并代码和配置指纹相同的批次"}


def compare_signal_streams(production_rows, replay_rows):
    """逐日对照同代码共同记录；不以任一来源作为另一来源的成交证据。"""
    production = {str(row.get("code")): row for row in production_rows}
    replay = {str(row.get("code")): row for row in replay_rows}
    result = {}
    for code in set(production) | set(replay):
        live, backtest = production.get(code), replay.get(code)
        if live is None or backtest is None:
            result[code] = "无生产记录" if live is None else "无回放记录"
            continue
        def daily(row):
            timeline = row.get("timeline") or []
            if timeline:
                return {d["day"]: d for d in timeline if d.get("signal_records", d.get("records", 0)) > 0}
            return {row.get("first_day"): {"first_ts": row.get("first_ts"), "first_price": row.get("reference")}}
        live_days, replay_days = daily(live), daily(backtest)
        common_days = sorted(set(live_days) & set(replay_days))
        if not common_days:
            result[code] = "无共同记录日：生产{} / 回放{}".format(live.get("first_day"), backtest.get("first_day"))
            continue
        comparisons = []
        for day in common_days:
            live_point, replay_point = live_days[day], replay_days[day]
            try:
                gap = (float(replay_point["first_ts"]) - float(live_point["first_ts"])) / 60.0
                if not math.isfinite(gap):
                    raise ValueError("记录时间无效")
                if abs(gap) <= 3:
                    reference = float(live_point["first_price"])
                    replay_price = float(replay_point["first_price"])
                    if not math.isfinite(reference) or reference <= 0 or not math.isfinite(replay_price) or replay_price <= 0:
                        raise ValueError("生产参考价无效")
                    delta = (replay_price / reference - 1) * 100
                    comparisons.append("{}首记录相差{:+.1f}分，价差{:+.2f}%".format(day, gap, delta))
                else:
                    comparisons.append("{}首记录相差{:+.1f}分，未作同刻价格比较".format(day, gap))
            except (KeyError, TypeError, ValueError, OverflowError):
                comparisons.append("{}来源时间或参考价不完整".format(day))
        result[code] = "｜".join(comparisons)
    return result
