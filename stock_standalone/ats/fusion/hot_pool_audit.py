"""冻结真实输入的全市场多日热榜审计；标签仅用于事后评价，不反馈给状态机。"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import time

import numpy as np

ACTIVE = {"BOTTOM_WATCH", "TREND_WATCH", "CORE_LEADER"}
OUTCOME_DEFINITION = "next20 genuine positive-volume bars starting at/after observation; +2% before -1.5%; same-bar adverse-first; short horizon unknown"


def fingerprint(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mapping_provenance():
    """当前静态映射的旁路证据；文件日期不等于历史成员生效日期。"""
    from ats.fusion.sector import get_sector_map, get_theme_map
    output = []
    hashes = {}
    for kind, obj, field in (("industry", get_sector_map(), "code2sector"),
                             ("theme", get_theme_map(), "code2tags")):
        path = Path(obj.path) if obj.path else None
        members = getattr(obj, field, {})
        if path and path.is_file() and str(path) not in hashes:
            hashes[str(path)] = fingerprint(path)
        output.append(dict(kind=kind, path=str(path) if path else None,
            file_sha256=hashes.get(str(path)), members=len(members), valid_asof_day=None,
            memory_sha256=hashlib.sha256(json.dumps(members, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()))
    return output


def _json_native(item):
    if isinstance(item, np.generic):
        return item.item()
    raise TypeError(f"Unsupported audit value: {type(item).__name__}")


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False, default=_json_native), encoding="utf-8")


def published_series(replay, code, day):
    """保留原bar形成起点；发布时间晚于观察不代表bar整段都在观察之后。"""
    from ats.fusion.replay import day_bounds
    series = replay._slice_day(code, day)
    if series is not None:
        start, end = day_bounds(day)
        raw = replay.cache[code]
        stamps = raw["time"].astype("int64")
        series["bar_start_ts"] = stamps[(stamps >= start) & (stamps < end)][:-1]
    return series


def independent_reference(series, daily):
    """以MA趋势/昨日高点与连续3次分时承接建立参考，不使用热榜资格或评分。"""
    close, vwap, volume = (np.asarray(series[k]) for k in ("close", "vwap", "volume"))
    usable = np.isfinite(close) & (close > 0) & np.isfinite(vwap) & (vwap > 0) & (volume > 0)
    ma5, ma10, ma20 = (float(daily.get(k) or 0) for k in ("ma5", "ma10", "ma20"))
    trend = ma5 >= ma10 >= ma20 > 0 and float(daily.get("ret10d") or 0) >= 5
    high = float(daily.get("hi_10d") or 0)
    shape = ((close >= ma10) if trend else np.zeros(len(close), dtype=bool))
    if high > 0:
        shape |= close >= high * 1.002
    supported = usable & shape & (close >= vwap)
    confirmed = np.zeros(len(close), dtype=bool)
    # 窗口只含当时已经可用的原始bar；中断超过6分钟不拼接成连续承接。
    for i in range(2, len(close)):
        if (supported[i - 2:i + 1].all()
                and np.diff(series["ts"][i - 2:i + 1]).max() <= 360):
            confirmed[i] = True
    first = np.flatnonzero(confirmed)
    return dict(supported=supported, confirmed=confirmed,
                first_ts=float(series["ts"][first[0]]) if len(first) else None)


def forward_outcome(series, timestamp, entry, horizon=20, gain_pct=2.0, loss_pct=1.5):
    """后20个真实发布bar，+2%先于-1.5%；同bar双触按走坏，末尾不足则unknown。"""
    valid = (np.asarray(series["ts"]) > timestamp) & (np.asarray(series["volume"]) > 0)
    valid &= np.asarray(series.get("bar_start_ts", series["ts"])) >= timestamp
    positions = np.flatnonzero(valid)[:horizon]
    if len(positions) < horizon or not math.isfinite(entry) or entry <= 0:
        return dict(status="unknown", valid_bars=len(positions))
    high = np.asarray(series["high"])[positions]
    low = np.asarray(series["low"])[positions]
    if not (np.isfinite(high).all() and np.isfinite(low).all() and (low > 0).all()):
        return dict(status="unknown", valid_bars=len(positions))
    up = np.flatnonzero(high >= entry * (1 + gain_pct / 100))
    down = np.flatnonzero(low <= entry * (1 - loss_pct / 100))
    if len(down) and (not len(up) or down[0] <= up[0]):
        status = "adverse_first"
    elif len(up):
        status = "follow_through"
    else:
        status = "stalled"
    return dict(status=status, valid_bars=len(positions),
                mfe_pct=round((float(high.max()) / entry - 1) * 100, 3),
                mae_pct=round((float(low.min()) / entry - 1) * 100, 3))


class DayAudit:
    def __init__(self, replay, daily_context, day, targets=None):
        self.day = day
        self.series = {}
        self.reference = {}
        self.daily = {}
        for code in replay.cache:
            # 已知A股代码段 + 昨日日线；排除指数、基金和没有日线契约的数据。
            if not (code.startswith(("00", "30", "60", "68", "43", "83", "87", "88", "92"))):
                continue
            daily = daily_context.asof(code, day)
            series = published_series(replay, code, day)
            if series is None or not daily.get("ma20") or len(series["ts"]) < 6:
                continue
            self.series[code] = series
            self.daily[code] = daily
            self.reference[code] = independent_reference(series, daily)
        self.first_visible = {}
        self.seen_samples = Counter()
        self.support_samples = Counter()
        self.hidden_support_samples = Counter()
        self.rank_hidden_support_samples = Counter()
        self.last_quote = {}
        self.ever_visible = set()
        self.visible_samples = Counter()
        self.first_rank_visible = {}
        self.reference_samples = 0
        self.reference_rank_missing = 0
        self.reference_pool_missing = 0
        self.targets = set(targets or ())
        self.reference_probes = {}
        self.first_filtered_visible = {}
        self.first_default_visible = {}
        self.first_local_priority = {}
        self.evidence_counts = Counter()

    def frame(self, state, timestamp, quotes):
        from ats.ui.hot_pool_presenter import project
        visible_stocks = [s for s in state.seats.values() if s.seat in ACTIVE
            or s.evidence.get("tracking_reserve")
            or (s.seat == "NONE" and s.evidence.get("historical_observation"))]
        projected, _ = project(visible_stocks, state.observation_history, timestamp,
            dict(quality="repair", exclude_chasing=True, equity_only=True, limit=60, sort="priority"))
        filtered = {s.code for s, info in projected if info["fresh"]}
        defaults, _ = project(visible_stocks, state.observation_history, timestamp,
            dict(quality="all", exclude_chasing=True, equity_only=True, limit=60, sort="priority"))
        default_codes = {s.code for s, info in defaults if info["fresh"]}
        preferred = {s.code for s, info in defaults if info["fresh"] and info["preferred"]}
        for code, quote in quotes.items():
            if code not in self.series or quote["ts"] <= self.last_quote.get(code, 0):
                continue
            self.last_quote[code] = quote["ts"]
            if code in default_codes:
                self.first_default_visible.setdefault(code, dict(ts=timestamp, price=quote["price"]))
            if code in filtered:
                self.first_filtered_visible.setdefault(code, dict(ts=timestamp, price=quote["price"]))
            if code in preferred:
                self.first_local_priority.setdefault(code, dict(ts=timestamp, price=quote["price"]))
            local = state.local_turnover_state.get(code) or {}
            self.evidence_counts["quotes"] += 1
            self.evidence_counts["local_amount_known"] += local.get("direction_amount_yuan") is not None
            self.evidence_counts["local_volume_known"] += local.get("direction_volume") is not None
            self.evidence_counts["provider_flow_valid"] += (quote.get("selection_evidence") or {}).get("funds_status") == "valid"
            stock = state.seats.get(code)
            current = stock is not None and state._seat_is_current(stock, timestamp)
            rank_visible = current and stock.seat in ACTIVE
            visible = current and (rank_visible or stock.evidence.get("tracking_reserve"))
            self.seen_samples[code] += 1
            if visible:
                self.visible_samples[code] += 1
                self.ever_visible.add(code)
                self.first_visible.setdefault(code, dict(ts=timestamp, price=quote["price"],
                    seat=stock.seat, stage=stock.evidence.get("structure_strength", {}).get("stage"),
                    source=state.candidates[code].source))
            if rank_visible:
                strength = stock.evidence.get("structure_strength") or {}
                self.first_rank_visible.setdefault(code, dict(ts=timestamp, price=quote["price"],
                    source=state.candidates[code].source, stage=strength.get("stage"),
                    score=stock.watch_score,
                    structure_reason=strength.get("reason"),
                    structure_qualified=bool(strength.get("qualified")),
                    structure_score=strength.get("score"),
                    vwap_extension_penalty=strength.get("vwap_extension_penalty"),
                    volume_ratio=strength.get("volume_ratio"),
                    vwap_bias_pct=strength.get("vwap_bias_pct"),
                    pullback_pct=strength.get("pullback_pct"),
                    cost_aligned=strength.get("cost_aligned"),
                    hold_days=strength.get("hold_days"),
                    cost_lift_pct=strength.get("cost_lift_pct"),
                    historical_strength_pct=strength.get("historical_strength_pct")))
            series = self.series[code]
            index = int(np.searchsorted(series["ts"], quote["ts"]))
            if (index < len(series["ts"]) and series["ts"][index] == quote["ts"]
                    and self.reference[code]["supported"][index] and code in self.ever_visible):
                self.support_samples[code] += 1
                if not visible:
                    self.hidden_support_samples[code] += 1
                if not rank_visible:
                    self.rank_hidden_support_samples[code] += 1
            reference_ts = self.reference[code]["first_ts"]
            if (reference_ts is not None and quote["ts"] >= reference_ts
                    and index < len(series["ts"]) and self.reference[code]["supported"][index]):
                self.reference_samples += 1
                self.reference_rank_missing += not rank_visible
                self.reference_pool_missing += not visible
            if (code in self.targets and code not in self.reference_probes
                    and reference_ts is not None and quote["ts"] >= reference_ts):
                from ats.fusion.hot_pool import evaluate_10v_quality
                from ats.fusion.structure_strength import build_structure_strength
                daily = self.daily[code]
                dual = evaluate_10v_quality(daily, {"freshness": "same_day", "trade_date": self.day,
                    "vwap": {"timing": {"freshness": "same_day"}}}, self.day,
                    today_vwap=quote["vwap"], today_volume=quote["volume"], evaluated_at=timestamp)
                ref = dual.dynamic_10v if dual.dynamic_10v_usable else dual.static_10v if dual.static_quality == "verified_amt_vol" else 0.0
                strength = build_structure_strength(quote, daily, ref)
                leaders = [s for s in state.seats.values() if s.seat == "TREND_WATCH" and state._seat_is_current(s, timestamp)]
                self.reference_probes[code] = dict(ts=timestamp, candidate=code in state.candidates,
                    source=state.candidates[code].source if code in state.candidates else None,
                    seat=stock.seat if stock else None, score=stock.evidence.get("seat_scores", {}).get("TREND_WATCH") if stock else None,
                    admission_status=stock.evidence.get("admission_status") if stock else None,
                    structure=strength, trend_cutoff=min((s.watch_score for s in leaders), default=None),
                    weak_trend_slots=sum(not (s.evidence.get("today_self_evidence") or
                        (s.evidence.get("structure_strength") or {}).get("qualified")) for s in leaders),
                    percent=quote["percent"], price=quote["price"], vwap=quote["vwap"],
                    daily_v5=daily.get("vwap5"), daily_v10=daily.get("vwap10"),
                    candidate_gate_counts=state.frame_diagnostics.get("rejection_counts", {}))

    def finish(self, result):
        opportunities, missed, late, early, leads = [], [], [], [], []
        positive, positive_detected = [], []
        rows = []
        for code, series in self.series.items():
            reference = self.reference[code]
            found = self.first_visible.get(code)
            first = reference["first_ts"]
            status = None
            if first is not None:
                opportunities.append(code)
                if found is None:
                    missed.append(code)
                elif found["ts"] > first + 360:
                    late.append(code)
                else:
                    early.append(code)
                if found:
                    leads.append((found["ts"] - first) / 60)
                pos = int(np.searchsorted(series["ts"], first))
                status = forward_outcome(series, first, float(series["close"][pos]))["status"]
                if status == "follow_through":
                    positive.append(code)
                    if found and found["ts"] <= first + 360:
                        positive_detected.append(code)
            outcome = forward_outcome(series, found["ts"], found["price"]) if found else None
            rank_found = self.first_rank_visible.get(code)
            rows.append(dict(code=code, reference_ts=first, first_visible=found,
                first_filtered_visible=self.first_filtered_visible.get(code),
                first_default_visible=self.first_default_visible.get(code),
                first_local_priority=self.first_local_priority.get(code),
                first_rank_visible=self.first_rank_visible.get(code), reference_probe=self.reference_probes.get(code),
                rank_outcome=forward_outcome(series, rank_found["ts"], rank_found["price"]) if rank_found else None,
                outcome=outcome, reference_outcome=status, supported_samples=self.support_samples[code],
                hidden_supported_samples=self.hidden_support_samples[code],
                rank_hidden_supported_samples=self.rank_hidden_support_samples[code],
                candidate=code in result.hot_pool_candidates,
                final_seat=result.hot_pool_seats.get(code, {}).get("seat")))
        outcomes = Counter(r["outcome"]["status"] for r in rows if r["outcome"])
        known = sum(outcomes[k] for k in ("adverse_first", "follow_through", "stalled"))
        events = result.hot_pool_events
        evictions = [e for e in events if e["type"] == "SEAT_EVICTION"]
        reasons = Counter(e["reason"] for e in evictions)
        phantom = [c for c, s in result.hot_pool_seats.items()
                   if c in self.series and s.get("first_observed_ts_today", 0) and c not in self.ever_visible]
        capacity_cycles = Counter(e["code"] for e in evictions if "capacity" in e["reason"])
        supported = sum(self.support_samples.values())
        hidden = sum(self.hidden_support_samples.values())
        rank_hidden = sum(self.rank_hidden_support_samples.values())
        start = datetime.strptime(self.day, "%Y-%m-%d").timestamp()
        complete = sum(len(s["ts"]) >= 50 and s["ts"][0] <= start + 10 * 3600
                       and s["ts"][-1] >= start + 14 * 3600 + 50 * 60 for s in self.series.values())
        bar_counts = [len(s["ts"]) for s in self.series.values()]
        summary = dict(day=self.day, labelled_codes=len(self.series), opportunities=len(opportunities),
            rank_early=sum(first is not None and c in self.first_rank_visible
                and self.first_rank_visible[c]["ts"] <= first + 360 for c, first in
                ((c, r["first_ts"]) for c, r in self.reference.items())),
            reference_supported_samples=self.reference_samples,
            reference_rank_missing=self.reference_rank_missing, reference_pool_missing=self.reference_pool_missing,
            session_coverage=dict(morning_and_close_with_50_bars=int(complete),
                median_published_bars=float(np.median(bar_counts)) if bar_counts else None,
                thin_day=bool(len(self.series) < 1000 or complete < .8 * len(self.series))),
            missed=len(missed), late=len(late), early=len(early),
            early_recall=round(len(early) / len(opportunities), 4) if opportunities else None,
            positive_opportunities=len(positive), positive_early_detected=len(positive_detected),
            positive_early_recall=round(len(positive_detected) / len(positive), 4) if positive else None,
            discovery_delay_minutes_median=round(float(np.median(leads)), 2) if leads else None,
            visible_codes=len(self.ever_visible), raw_observed_never_visible=len(phantom),
            outcomes=dict(outcomes), outcome_known=known,
            adverse_first_rate=round(outcomes["adverse_first"] / known, 4) if known else None,
            follow_through_rate=round(outcomes["follow_through"] / known, 4) if known else None,
            supported_samples=supported, hidden_supported_samples=hidden,
            hidden_support_rate=round(hidden / supported, 4) if supported else None,
            rank_hidden_supported_samples=rank_hidden,
            rank_hidden_support_rate=round(rank_hidden / supported, 4) if supported else None,
            eviction_reasons=dict(reasons), repeated_capacity_eviction_codes=sum(v > 1 for v in capacity_cycles.values()),
            capacity_eviction_events=sum(capacity_cycles.values()), events=len(events),
            missed_examples=[r for r in rows if r["code"] in set(missed)][:30],
            false_positive_examples=[r for r in rows if r["outcome"] and r["outcome"]["status"] == "adverse_first"][:30])
        summary["rank_early_recall"] = round(summary["rank_early"] / len(opportunities), 4) if opportunities else None
        summary["rank_positive_early"] = sum(r["reference_outcome"] == "follow_through" and r["first_rank_visible"] is not None
            and r["first_rank_visible"]["ts"] <= r["reference_ts"] + 360 for r in rows)
        summary["rank_positive_early_recall"] = round(summary["rank_positive_early"] / len(positive), 4) if positive else None
        summary["reference_rank_gap"] = round(self.reference_rank_missing / self.reference_samples, 4) if self.reference_samples else None
        summary["reference_pool_gap"] = round(self.reference_pool_missing / self.reference_samples, 4) if self.reference_samples else None
        rank_outcomes = Counter(forward_outcome(self.series[c], f["ts"], f["price"])["status"] for c, f in self.first_rank_visible.items())
        summary["rank_outcomes"] = dict(rank_outcomes)
        summary["selection_evidence_coverage"] = dict(self.evidence_counts)
        for label, found_rows in (("default", self.first_default_visible), ("filtered", self.first_filtered_visible), ("local_priority", self.first_local_priority)):
            outcomes = Counter(forward_outcome(self.series[c], f["ts"], f["price"])["status"]
                               for c, f in found_rows.items())
            measured = sum(outcomes[k] for k in ("adverse_first", "follow_through", "stalled"))
            early_count = sum(c in found_rows and found_rows[c]["ts"] <= self.reference[c]["first_ts"] + 360
                              for c in opportunities)
            summary[label] = dict(visible=len(found_rows), early=early_count, opportunities=len(opportunities),
                missed=sum(c not in found_rows for c in opportunities),
                early_recall=early_count / len(opportunities) if opportunities else None,
                positive_early=sum(c in found_rows and found_rows[c]["ts"] <= self.reference[c]["first_ts"] + 360 for c in positive),
                positive_opportunities=len(positive), outcomes=dict(outcomes), outcome_known=measured,
                adverse_first_rate=outcomes["adverse_first"] / measured if measured else None)
        return summary, rows


def aggregate(summaries):
    totals = Counter()
    outcomes = Counter()
    for summary in summaries:
        for key in ("labelled_codes", "opportunities", "missed", "late", "early", "positive_opportunities",
                    "positive_early_detected", "visible_codes", "raw_observed_never_visible", "outcome_known",
                    "supported_samples", "hidden_supported_samples", "capacity_eviction_events", "events"):
            totals[key] += summary[key]
        outcomes.update(summary["outcomes"])
        totals["rank_hidden_supported_samples"] += summary.get("rank_hidden_supported_samples", summary["hidden_supported_samples"])
    output = dict(totals, outcomes=dict(outcomes))
    for label, numerator, denominator in (("early_recall", totals["early"], totals["opportunities"]),
        ("positive_early_recall", totals["positive_early_detected"], totals["positive_opportunities"]),
        ("adverse_first_rate", outcomes["adverse_first"], totals["outcome_known"]),
        ("hidden_support_rate", totals["hidden_supported_samples"], totals["supported_samples"])):
        output[label] = round(numerator / denominator, 4) if denominator else None
    output["rank_hidden_support_rate"] = (round(totals["rank_hidden_supported_samples"] / totals["supported_samples"], 4)
                                          if totals["supported_samples"] else None)
    if summaries and all("rank_early" in s for s in summaries):
        for key in ("rank_early", "rank_positive_early", "reference_supported_samples", "reference_rank_missing", "reference_pool_missing"):
            output[key] = sum(s.get(key, 0) for s in summaries)
        for name, n, d in (("rank_early_recall", output["rank_early"], totals["opportunities"]),
                          ("rank_positive_early_recall", output["rank_positive_early"], totals["positive_opportunities"]),
                          ("reference_rank_gap", output["reference_rank_missing"], output["reference_supported_samples"])):
            output[name] = round(n / d, 4) if d else None
        rank_outcomes = Counter()
        for s in summaries:
            rank_outcomes.update(s.get("rank_outcomes", {}))
        known = sum(rank_outcomes[k] for k in ("adverse_first", "follow_through", "stalled"))
        output["rank_outcomes"] = dict(rank_outcomes)
        output["rank_adverse_first_rate"] = round(rank_outcomes["adverse_first"] / known, 4) if known else None
    for label in ("default", "filtered", "local_priority"):
        if summaries and all(label in s for s in summaries):
            combined = Counter()
            outcomes = Counter()
            for summary in summaries:
                combined.update({k: v for k, v in summary[label].items() if isinstance(v, int)})
                outcomes.update(summary[label]["outcomes"])
            output[label] = dict(combined, outcomes=dict(outcomes),
                early_recall=combined["early"] / combined["opportunities"] if combined["opportunities"] else None,
                adverse_first_rate=outcomes["adverse_first"] / combined["outcome_known"] if combined["outcome_known"] else None)
    return output


def relabel_run(source, inputs, output):
    """冻结已有发现轨迹，仅重算事后标签，绝不重新挑选历史信号。"""
    source, inputs, output = map(Path, (source, inputs, output))
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    if manifest["status"] != "complete" or not manifest.get("inputs_unchanged"):
        raise ValueError("只能重标完整且输入未变化的轨迹")
    if any(fingerprint(inputs / name) != value for name, value in manifest["input_sha256"].items()):
        raise ValueError("重标输入与原轨迹不同")
    from ats.fusion.replay import DayReplay, ReplayConfig
    from sys_utils import get_app_root
    replay = DayReplay(cache_path=str(inputs / "minute_kline_cache.pkl"), config=ReplayConfig(
        track=False, persist_context=False, use_production_history=False, market_path=os.devnull))
    summaries = []
    for day in manifest["days"]:
        data = json.loads((source / (day + ".json")).read_text(encoding="utf-8"))
        summary, rows = data["summary"], data["rows"]
        outcomes = Counter()
        positive = detected = 0
        for row in rows:
            series = published_series(replay, row["code"], day)
            found, reference_ts = row["first_visible"], row["reference_ts"]
            if found:
                row["outcome"] = forward_outcome(series, found["ts"], found["price"])
                outcomes[row["outcome"]["status"]] += 1
            if row.get("first_rank_visible"):
                ranked = row["first_rank_visible"]
                row["rank_outcome"] = forward_outcome(series, ranked["ts"], ranked["price"])
            if reference_ts is not None:
                index = int(np.searchsorted(series["ts"], reference_ts))
                row["reference_outcome"] = forward_outcome(series, reference_ts, float(series["close"][index]))["status"]
                if row["reference_outcome"] == "follow_through":
                    positive += 1
                    detected += bool(found and found["ts"] <= reference_ts + 360)
        known = sum(outcomes[k] for k in ("adverse_first", "follow_through", "stalled"))
        summary.update(outcomes=dict(outcomes), outcome_known=known, positive_opportunities=positive,
            positive_early_detected=detected, positive_early_recall=round(detected / positive, 4) if positive else None,
            adverse_first_rate=round(outcomes["adverse_first"] / known, 4) if known else None,
            follow_through_rate=round(outcomes["follow_through"] / known, 4) if known else None,
            false_positive_examples=[r for r in rows if r["outcome"] and r["outcome"]["status"] == "adverse_first"][:30])
        if rows and "first_rank_visible" in rows[0]:
            summary["rank_positive_early"] = sum(r["reference_outcome"] == "follow_through" and r["first_rank_visible"] is not None
                and r["first_rank_visible"]["ts"] <= r["reference_ts"] + 360 for r in rows)
            summary["rank_outcomes"] = dict(Counter(r["rank_outcome"]["status"] for r in rows if r.get("rank_outcome")))
        summaries.append(summary)
        write_json(output / (day + ".json"), dict(summary=summary, rows=rows))
        replay._day_cache.clear()
    manifest.update(derived_from=str(source.resolve()), label_code_sha256=fingerprint(Path(get_app_root()) / "ats/fusion/hot_pool_audit.py"),
                    original_outcome_definition=manifest["definitions"]["outcome"])
    manifest["definitions"]["outcome"] = OUTCOME_DEFINITION
    write_json(output / "manifest.json", manifest)
    write_json(output / "summary.json", dict(days=summaries, total=aggregate(summaries)))
    return aggregate(summaries)


def compare_runs(baseline, candidate, output):
    baseline, candidate, output = map(Path, (baseline, candidate, output))
    manifests = [json.loads((root / "manifest.json").read_text(encoding="utf-8")) for root in (baseline, candidate)]
    if any(m["status"] != "complete" or not m.get("inputs_unchanged") for m in manifests):
        raise ValueError("仅比较已完成且冻结输入未变化的审计")
    if (manifests[0]["input_sha256"] != manifests[1]["input_sha256"]
            or manifests[0]["definitions"] != manifests[1]["definitions"]):
        raise ValueError("输入或评价定义不同，拒绝直接比较")
    if all(m.get("mapping_sources") for m in manifests):
        signatures = [[(s["kind"], s["memory_sha256"]) for s in m["mapping_sources"]] for m in manifests]
        if signatures[0] != signatures[1]:
            raise ValueError("板块成员映射不同，拒绝直接比较")
    summaries = [json.loads((root / "summary.json").read_text(encoding="utf-8"))["days"] for root in (baseline, candidate)]
    old, new = ({row["day"]: row for row in values} for values in summaries)
    if old.keys() != new.keys():
        raise ValueError("比较的交易日不一致")
    for day in new:
        if any(old[day][key] != new[day][key] for key in ("labelled_codes", "opportunities", "positive_opportunities")):
            raise ValueError(f"{day} 独立参考分母不同，拒绝比较")
        if ("reference_supported_samples" in old[day] and "reference_supported_samples" in new[day]
                and old[day]["reference_supported_samples"] != new[day]["reference_supported_samples"]):
            raise ValueError(f"{day} 主榜持续跟踪参考分母不同，拒绝比较")
    full_days = [day for day in new if not new[day].get("session_coverage", {}).get("thin_day", True)]
    groups = {"full_sessions": full_days,
        "development": [d for d in full_days if d <= "2026-11-03"],
        "temporal_check": [d for d in full_days if "2026-11-04" <= d <= "2026-11-06"],
        "previously_inspected": [d for d in full_days if d >= "2026-11-09"]}
    report = dict(baseline=str(baseline.resolve()), candidate=str(candidate.resolve()),
        input_sha256=manifests[1]["input_sha256"],
        excluded_partial_days=[d for d in new if d not in full_days],
        groups={name: dict(days=days, baseline=aggregate([old[d] for d in days]),
                          candidate=aggregate([new[d] for d in days])) for name, days in groups.items()},
        per_day=[dict(day=day, baseline=old[day], candidate=new[day]) for day in new])
    paired = Counter()
    rank_paired = Counter()
    main_remaining = Counter()
    incremental_main = {}
    main_cases = []
    remaining = Counter()
    cases = []
    by_source = {"baseline": {}, "candidate": {}}
    rank_by_source = {"baseline": {}, "candidate": {}}
    for day in full_days:
        data = [json.loads((root / (day + ".json")).read_text(encoding="utf-8"))["rows"] for root in (baseline, candidate)]
        previous = {r["code"]: r for r in data[0]}
        for label, rows in zip(("baseline", "candidate"), data):
            for row in rows:
                if row["first_visible"] and row["outcome"]:
                    source = row["first_visible"]["source"]
                    counts = by_source[label].setdefault(source, Counter())
                    counts[row["outcome"]["status"]] += 1
                if row.get("first_rank_visible") and row.get("rank_outcome"):
                    source = row["first_rank_visible"]["source"]
                    counts = rank_by_source[label].setdefault(source, Counter())
                    counts[row["rank_outcome"]["status"]] += 1
        for row in data[1]:
            prior = previous[row["code"]]
            if (prior["reference_ts"] != row["reference_ts"]
                    or prior["reference_outcome"] != row["reference_outcome"]):
                raise ValueError(f"{day} {row['code']} 独立参考或标签不同")
            a, b = prior["outcome"], row["outcome"]
            if a and b and "unknown" not in (a["status"], b["status"]):
                paired["common_known"] += 1
                paired["baseline_adverse_first"] += a["status"] == "adverse_first"
                paired["candidate_adverse_first"] += b["status"] == "adverse_first"
            a, b = prior.get("rank_outcome"), row.get("rank_outcome")
            if a and b and "unknown" not in (a["status"], b["status"]):
                rank_paired["common_known"] += 1
                rank_paired["baseline_adverse_first"] += a["status"] == "adverse_first"
                rank_paired["candidate_adverse_first"] += b["status"] == "adverse_first"
            if row.get("first_rank_visible") and not prior.get("first_rank_visible") and b:
                source = row["first_rank_visible"]["source"]
                counts = incremental_main.setdefault(source, Counter())
                counts[b["status"]] += 1
            if row["reference_outcome"] != "follow_through":
                continue
            ranked = row.get("first_rank_visible")
            if "first_rank_visible" in row and (not ranked or ranked["ts"] > row["reference_ts"] + 360):
                reason = "late" if ranked else "not_candidate" if not row["candidate"] else "not_ranked"
                main_remaining[reason] += 1
                main_cases.append(dict(day=day, reason=reason, **row))
            found = row["first_visible"]
            if found and found["ts"] <= row["reference_ts"] + 360:
                continue
            reason = "late" if found else "not_candidate" if not row["candidate"] else "not_visible"
            remaining[reason] += 1
            cases.append(dict(day=day, reason=reason, **row))
    report.update(common_known_cohort=dict(paired), remaining_positive_miss_layers=dict(remaining),
                  first_visible_outcomes_by_source=by_source, main_common_known_cohort=dict(rank_paired),
                  first_main_outcomes_by_source=rank_by_source, incremental_main_outcomes_by_source=incremental_main,
                  main_remaining_positive_miss_layers=dict(main_remaining))
    write_json(output / "comparison.json", report)
    write_json(output / "remaining_positive_misses.json", cases)
    write_json(output / "main_remaining_positive_misses.json", main_cases)
    lines = ["# 多交易日真实缓存热榜审计", "", "主比较仅包含覆盖早盘与尾盘的完整缓存交易日。", "",
             "## 观察池（包含候补，不作为主榜验收）", "",
             "| 日期 | 独立参考数 | 早期发现率：原→新 | 明显走坏率：原→新 | 容量淘汰：原→新 |", "|---|---:|---:|---:|---:|"]
    def pct(value):
        return "--" if value is None else f"{value:.2%}"
    for day in full_days:
        a, b = old[day], new[day]
        lines.append(f"| {day} | {b['opportunities']} | {pct(a['early_recall'])} → {pct(b['early_recall'])} | "
                     f"{pct(a['adverse_first_rate'])} → {pct(b['adverse_first_rate'])} | {a['capacity_eviction_events']} → {b['capacity_eviction_events']} |")
    if full_days and all("rank_early_recall" in s for s in list(old.values()) + list(new.values())):
        lines += ["", "## 主榜独立验收（候补不计入）", "",
                  "| 日期 | 早期发现率：原→新 | 正例早发现：原→新 | 固定参考空窗：原→新 | 明显走坏率：原→新 |",
                  "|---|---:|---:|---:|---:|"]
        for day in full_days:
            a, b = aggregate([old[day]]), aggregate([new[day]])
            lines.append(f"| {day} | {pct(a['rank_early_recall'])} → {pct(b['rank_early_recall'])} | "
                         f"{pct(a['rank_positive_early_recall'])} → {pct(b['rank_positive_early_recall'])} | "
                         f"{pct(a['reference_rank_gap'])} → {pct(b['reference_rank_gap'])} | "
                         f"{pct(a['rank_adverse_first_rate'])} → {pct(b['rank_adverse_first_rate'])} |")
    lines += ["", "口径、分母、源文件SHA256及分组统计见 comparison.json；逐股残留漏检见 remaining_positive_misses.json。",
              "走坏率只统计有完整未来20个真实成交bar的观察；不足观察窗单列unknown。", "",
              "时序复核集在本轮可见，不能视为统计独立的盲测留出集；价格路径标签不等于交易收益。"]
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="新的隔离输出目录，不覆盖已有目录")
    parser.add_argument("--inputs", help="已有冻结输入目录；省略时复制本机缓存与日线")
    parser.add_argument("--days", nargs="*")
    parser.add_argument("--compare", nargs=2, metavar=("BASELINE", "CANDIDATE"), help="比较两次完整且输入相同的审计")
    parser.add_argument("--relabel", help="只重算已完成轨迹的未来标签，需指定--inputs")
    parser.add_argument("--observer-only", action="store_true", help="跳过无关的梯度个股评分，仍逐帧审计全市场热榜")
    parser.add_argument("--no-continuity", action="store_true", help="对照组关闭历史结构接续")
    parser.add_argument("--native-volume-ratio", action="store_true", help="旧口径对照：使用当日此前bar量比")
    parser.add_argument("--same-clock-volume-ratio", action="store_true", help="实验：历史累计量替代短窗准入量比")
    parser.add_argument("--attribution", help="只读归因目标JSON，不改变全市场候选、评分或分母")
    parser.add_argument("--evidence-root", help="可选真实资金时间归档；先复制冻结，不能用最新快照回填旧日")
    args = parser.parse_args(argv)
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    if args.relabel:
        if not args.inputs or args.compare:
            parser.error("--relabel需要--inputs且不能和--compare混用")
        print(json.dumps(relabel_run(args.relabel, args.inputs, output), ensure_ascii=True))
        return
    if args.compare:
        report = compare_runs(*args.compare, output)
        print(json.dumps(dict(output=str(output), groups=report["groups"],
            common_known_cohort=report["common_known_cohort"], remaining=report["remaining_positive_miss_layers"]), ensure_ascii=True))
        return
    import ats.fusion.context as context
    from ats.fusion.replay import DayReplay, ReplayConfig, default_cache_path
    inputs = Path(args.inputs).resolve() if args.inputs else output / "inputs"
    if not args.inputs:
        source_daily = context.get_daily_context().path
        inputs.mkdir()
        for source, name in ((default_cache_path(), "minute_kline_cache.pkl"), (source_daily, "daily.h5")):
            before = fingerprint(source)
            shutil.copyfile(source, inputs / name)
            if fingerprint(inputs / name) != before or fingerprint(source) != before:
                raise RuntimeError("冻结时输入发生变化，拒绝使用混合快照")
    input_hashes = {name: fingerprint(inputs / name) for name in ("minute_kline_cache.pkl", "daily.h5")}
    frozen_evidence = ""
    evidence_hashes = {}
    if args.evidence_root:
        source = Path(args.evidence_root).resolve()
        if not source.is_dir():
            raise ValueError("资金归档目录不存在")
        frozen_evidence = str(output / "evidence_inputs")
        for path in sorted(source.glob("????-??-??/*.json")):
            before = fingerprint(path)
            target = Path(frozen_evidence) / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            if fingerprint(path) != before or fingerprint(target) != before:
                raise RuntimeError("冻结资金归档时发生变化")
            evidence_hashes[str(path.relative_to(source))] = before
    context._CTX = context.DailyContext(str(inputs / "daily.h5"))
    if not context._CTX.ok:
        raise RuntimeError("冻结日线不可读")
    config = ReplayConfig(top_n=1 if args.observer_only else 300,
        structure_seed_n=0 if args.observer_only else 100,
        step=100000 if args.observer_only else 5, enable_hot_pool=True, track=False,
        persist_context=False, use_production_history=False, market_path=os.devnull,
        hot_pool_continuity=not args.no_continuity,
        selection_evidence_root=frozen_evidence,
        hot_pool_same_clock_volume=args.same_clock_volume_ratio and not args.native_volume_ratio)
    replay = DayReplay(cache_path=str(inputs / "minute_kline_cache.pkl"), config=config)
    available = replay.days()
    days = args.days or available
    if not days or days != sorted(set(days)) or any(day not in available for day in days):
        raise ValueError("交易日必须来自冻结缓存且按时间顺序、无重复")
    from sys_utils import get_app_root
    root = Path(get_app_root())
    from ats.fusion.hot_pool import HotPoolCalibratedConfig
    code_paths = ("ats/fusion/structure_strength.py", "ats/fusion/hot_pool.py", "ats/fusion/hot_pool_history.py", "ats/fusion/hot_pool_feed.py",
                  "ats/fusion/replay.py", "ats/fusion/hot_pool_audit.py", "ats/fusion/local_turnover.py",
                  "ats/fusion/selection_evidence.py", "ats/fusion/context.py", "ats/ui/hot_pool_presenter.py",
                  "ats/fusion/finance_evidence.py", "ats/fusion/posthoc_evidence.py", "ats/fusion/shadow.py",
                  "ats/tdx_realtime_fetcher.py", "ats/ui/hot_pool_controls.py", "ats/ui/fusion_ladder_dialog.py")
    manifest = dict(created_at=datetime.now().isoformat(), input_directory=str(inputs),
        input_sha256=input_hashes, config=asdict(config), days=days,
        evidence_sha256=evidence_hashes,
        filtered_view=dict(quality="repair", exclude_chasing=True, equity_only=True, limit=60, sort="priority"),
        default_view=dict(quality="all", exclude_chasing=True, equity_only=True, limit=60, sort="priority"),
        hot_pool_parameters=asdict(config.hot_pool_config or HotPoolCalibratedConfig()),
        mapping_sources=mapping_provenance(),
        code_sha256={name: fingerprint(root / name) for name in code_paths},
        scope="all cache equity-like codes with previous daily MA20 and >=6 genuine published bars",
        definitions=dict(reference="previous MA5>=MA10>=MA20 and ret10d>=5%, or previous 10d high breakout; 3 genuine supported bars",
            early="first visible no later than reference confirmation +6 wall-clock minutes",
            outcome=OUTCOME_DEFINITION,
            persistence="hidden share of independent supported genuine quotes after first visible",
            split="10/28-11/03 development; 11/04-11/06 temporal check; 11/09 previously inspected"),
        limitations=["缓存首日/缺失时段单列覆盖，缺失不填成有效实时行情", "价格标签不包含交易费用、T+1或可成交性，不代表交易收益",
                     "行业/概念使用当前静态成员映射，无按日历史生效快照；板块共振不是严格历史还原",
                     "参考为独立MA/前高量价代理，不是资金身份标签；不代表全A真实完整样本"], status="running")
    if not evidence_hashes:
        manifest["limitations"].append("无带采集时间的真实资金/流通盘归档；此回放资金保持未知，仅验证本地成交量方向与连续结构")
    write_json(output / "manifest.json", manifest)
    summaries = []
    for name, digest in manifest["code_sha256"].items():
        target = output / "source" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
        if fingerprint(target) != digest:
            raise RuntimeError("冻结审计源码时发生变化，拒绝混合版本")
    target_rows = json.loads(Path(args.attribution).read_text(encoding="utf-8")) if args.attribution else []
    for day in days:
        started = time.perf_counter()
        audit = DayAudit(replay, context._CTX, day, targets=[r["code"] for r in target_rows if r["day"] == day])
        replay._hot_pool_frame_hook = audit.frame
        result = replay.run_day(day)
        summary, rows = audit.finish(result)
        pool = replay.last_hot_pool
        snapshot = pool.to_dict()
        from ats.fusion.hot_pool import HotPoolState
        restored = HotPoolState.from_dict(snapshot)
        summary["continuity"] = dict(history_codes=len(pool.observation_history),
            multiday_codes=sum(len(records) > 1 for records in pool.observation_history.values()),
            history_diagnostics=pool.history_diagnostics,
            restart_history_equal=restored.observation_history == pool.observation_history,
            restart_local_turnover_equal=restored.local_turnover_state == pool.local_turnover_state,
            restart_seats_equal={c: s.to_dict() for c, s in restored.seats.items()} == snapshot["seats"])
        summary["elapsed_seconds"] = round(time.perf_counter() - started, 2)
        summaries.append(summary)
        write_json(output / (day + ".json"), dict(summary=summary, rows=rows))
        write_json(output / "summary.json", dict(days=summaries, total=aggregate(summaries)))
        print(json.dumps({k: v for k, v in summary.items() if not k.endswith("examples")}, ensure_ascii=True, default=_json_native), flush=True)
        replay._day_cache.clear()
        context._CTX._cache.clear()
    manifest["status"] = "complete"
    manifest["inputs_unchanged"] = all(fingerprint(inputs / name) == value for name, value in input_hashes.items())
    write_json(output / "manifest.json", manifest)
    print(json.dumps(dict(output=str(output), total=aggregate(summaries)), ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
