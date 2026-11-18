# -*- coding: utf-8 -*-
import gzip
import json
import os
import time
import weakref

import numpy as np
import pytest

from ats.fusion.history_events import HistoricalEvents
from ats.fusion.iteration import run_iterations
from ats.fusion.iteration import _atomic_json
from ats.fusion import paper_follow
from ats.fusion.cross_day import build_cross_day
from ats.fusion.replay import DayReplay, ReplayConfig, ReplayResult


def _ts(day, hm):
    return time.mktime(time.strptime(day + " " + hm, "%Y-%m-%d %H:%M"))


def test_history_is_visible_only_after_observation_and_excludes_backfill(tmp_path):
    day = "2026-10-29"
    folder = tmp_path / "logs" / "fusion_shadow"
    folder.mkdir(parents=True)
    rows = [
        {"ts": _ts(day, "10:00"), "code": "000568", "writer_pid": 10,
         "fusion": {"tier": 2, "rar": 70}},
        {"ts": _ts(day, "09:35"), "code": "002281", "writer_pid": 0,
         "writer_exe": "REPLAY_BACKFILL", "fusion": {"tier": 4}},
        {"ts": _ts(day, "09:36"), "code": "002282", "writer_pid": 12,
         "source": "backfill", "fusion": {"tier": 4}},
    ]
    (folder / (day + ".jsonl")).write_text("\n".join(json.dumps(x) for x in rows), encoding="utf-8")
    events = HistoricalEvents(str(tmp_path), day)
    assert events.advance(_ts(day, "09:59")) == []
    assert events.advance(_ts(day, "10:00"))[0][0] == "000568"
    assert events.stats["excluded_backfill"] == 2


def test_ledger_snapshot_cannot_be_used_before_snapshot_time(tmp_path):
    day = "2026-10-29"
    folder = tmp_path / "logs" / "signal_snapshots"
    folder.mkdir(parents=True)
    snapshot = {"date": day, "timestamp": day + "T14:00:00",
                "entries": {"000568": {"tier": "WATCH", "first_seen_ts": _ts(day, "09:40")}}}
    (folder / "signal_ledger_latest.json").write_text(json.dumps(snapshot), encoding="utf-8")
    events = HistoricalEvents(str(tmp_path), day)
    assert events.advance(_ts(day, "13:59")) == []
    assert events.advance(_ts(day, "14:00"))[0][1] == "ledger"


def test_replay_adds_historical_candidate_only_after_event(tmp_path, monkeypatch):
    day = "2026-10-27"
    folder = tmp_path / "logs" / "fusion_shadow"
    folder.mkdir(parents=True)
    row = {"ts": _ts(day, "10:00"), "code": "000002", "writer_pid": 10,
           "fusion": {"tier": 2, "rar": 70}}
    (folder / (day + ".jsonl")).write_text(json.dumps(row), encoding="utf-8")
    dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"),
             ("close", "f8"), ("volume", "f8"), ("cum_vol_start", "f8")]
    def bars(volume, falling=False):
        rows = []
        for d in ("2026-10-26", day):
            for i in range(40):
                p = 10.0 - i * 0.005 if falling and d == day else 10.0 + i * 0.002
                rows.append((_ts(d, "09:30") + i * 180, p, p * 1.001, p * 0.999, p, volume, 0))
        return np.array(rows, dtype=dtype)
    monkeypatch.setattr("ats.fusion.replay.get_daily_context", lambda: type("Ctx", (), {"ok": False})())
    monkeypatch.setattr("ats.fusion.replay.MarketHistory", lambda *args: type(
        "Hist", (), {"days": {str(i): i for i in range(5)}, "context_for": lambda *a, **k: None})())
    cfg = ReplayConfig(top_n=1, structure_seed_n=0, history_root=str(tmp_path),
                       track=False, cuts_mode="fixed", record_tier_min=4)
    result = DayReplay(cache={"000001": bars(2000), "000002": bars(1000, True)}, config=cfg).run_day(day)
    target = [r for r in result.records if r["code"] == "000002"]
    assert target and min(r["ts"] for r in target) >= row["ts"]
    assert target[0]["production_history"]["gradient"]["observed_ts"] == row["ts"]


def test_independent_replay_never_loads_production_events(tmp_path, monkeypatch):
    day = "2026-10-27"
    dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"),
             ("close", "f8"), ("volume", "f8"), ("cum_vol_start", "f8")]
    bars = np.array([(_ts(d, "09:30") + i * 180, 10, 10.1, 9.9, 10, 1000, 0)
                     for d in ("2026-10-26", day) for i in range(8)], dtype=dtype)
    monkeypatch.setattr("ats.fusion.history_events.HistoricalEvents", lambda *args: (_ for _ in ()).throw(AssertionError("生产事件不应被读取")))
    monkeypatch.setattr("ats.fusion.replay.get_daily_context", lambda: type("Ctx", (), {"ok": False})())
    monkeypatch.setattr("ats.fusion.replay.MarketHistory", lambda *args: type(
        "Hist", (), {"days": {str(i): i for i in range(5)}, "context_for": lambda *a, **k: None})())
    cfg = ReplayConfig(top_n=1, structure_seed_n=0, track=False, cuts_mode="fixed",
                       use_production_history=False, history_root=str(tmp_path))
    result = DayReplay(cache={"000001": bars}, config=cfg).run_day(day)
    assert result.meta["production_history"] == {"enabled": False}


def test_iteration_rejects_production_history_input(tmp_path):
    replay = type("Replay", (), {"cache": {"000001": [1]},
                  "cfg": ReplayConfig(persist_context=False, use_production_history=True)})()
    with pytest.raises(ValueError, match="禁用生产历史"):
        run_iterations(replay=replay, history_root=str(tmp_path), output_root=str(tmp_path / "runs"))
    assert not (tmp_path / "runs").exists()


def test_iteration_persists_isolated_and_carries_prior_observation(tmp_path, monkeypatch):
    days = ["2026-10-26", "2026-10-27", "2026-10-28"]
    from ats.fusion.liquidity_history import DailyLiquidityHistory
    import pandas as pd
    feature_path = tmp_path / "features.h5"
    pd.DataFrame([{"code": "000568", "date": "2026-10-27", "ratio": 5.5, "vol_ratio": 1.3},
                  {"code": "000568", "date": "2026-10-28", "ratio": 99.0, "vol_ratio": 9.9}]).to_hdf(
                      feature_path, key="daily_multiday_ratio", format="table")
    monkeypatch.setattr("ats.fusion.liquidity_history.DailyLiquidityHistory", lambda: DailyLiquidityHistory(feature_path))

    class FakeReplay:
        def __init__(self):
            self.cfg = ReplayConfig(persist_context=False, track=True, use_production_history=False)
            self.cache = {"000568": np.array(
                    [(_ts(d, hm) - 60, p) for d in days for hm, p in
                     (("09:57", 10.0), ("10:00", 10.0), ("14:57", 10.5), ("15:00", 10.5))],
                dtype=[("time", "i8"), ("close", "f8")])}
            self.tracker = None
            self.carried = []

        def days(self):
            return days

        def _prev_close(self, code, day):
            return 10.0

        def run_day(self, day, focus=(), carry_codes=(), progress=None):
            if day == days[0]:
                assert self.tracker is None
                assert self._last_day == ""
                assert not self._day_cache
            self.tracker = object()
            self.carried.append(list(carry_codes))
            row = {"code": "000568", "ts": _ts(day, "10:00"), "time": "10:00", "entry": 10.0,
                   "pct": 0.1, "tier": 1, "veto": "", "patterns": [] if day == days[1] else ["逆势收复启动"],
                   "reclaim_detail": {"vol_ratio": 1.1, "vwap": 9.9, "vwap3": 9.9, "vwap5": 9.9}}
            meta = {"initial_candidate_codes": ["000568"], "candidate_activation": {},
                    "focus_trace": {}, "market_codes": 1, "records_truncated": 0}
            return ReplayResult(day=day, records=[row], meta=meta)

    rp = FakeReplay()
    rp.tracker = object()
    rp._last_day = days[-1]
    rp._day_cache = {("000568", days[0]): "stale"}
    out = run_iterations(days=days, replay=rp, history_root=str(tmp_path), output_root=str(tmp_path / "runs"))
    assert rp.carried == [[], ["000568"], ["000568"]]
    assert out["manifest"]["status"] == "complete"
    assert len(out["manifest"]["engine_fingerprint"]) == 16
    assert not os.path.exists(tmp_path / "logs" / "fusion_state")
    with gzip.open(os.path.join(out["run_dir"], days[0] + ".json.gz"), "rt", encoding="utf-8") as f:
        artifact = json.load(f)
    assert artifact["summary"]["outcome_samples"] == 1
    assert artifact["summary"]["production_compare"]["available"] is False
    assert out["last_result"].meta["focus_selection"]["first_selected"][0]["ts"] == _ts(days[-1], "10:00")
    prior = out["last_result"].meta["liquidity_history"]["000568"]["history"][0]
    assert prior["date"] == "2026-10-27" and prior["turnover_pct"] == 5.5
    again = run_iterations(days=days, replay=rp, history_root=str(tmp_path), output_root=str(tmp_path / "runs"))
    assert again["run_dir"] != out["run_dir"]
    assert rp.carried == [[], ["000568"], ["000568"]] * 2
    assert again["manifest"]["timeline_policy"] == "replace_selected_days_after_complete"
    gap_replay = FakeReplay()
    gap_replay._day_cache = {}
    gap_output = run_iterations(days=[days[0], days[2]], replay=gap_replay,
                                history_root=str(tmp_path), output_root=str(tmp_path / "runs_gap"))
    assert gap_replay.carried == [[], ["000568"]]
    assert "未连续回放" in gap_output["manifest"]["completed"][-1]["summary"]["previous_observations"]["gap"]


@pytest.fixture
def _postclose_isolated_shadow_directory(monkeypatch):
    monkeypatch.setattr("ats.fusion.shadow_io.ram_directory", lambda directory: None)


def _postclose_ts(day, second=0):
    return time.mktime(time.strptime(day + " 10:00:00", "%Y-%m-%d %H:%M:%S")) + second


def _postclose_row(day, code="000001", second=0, **extra):
    return dict(code=code, ts=_postclose_ts(day, second), trade_date=day, price=10 + second / 100,
                name="观察股", fusion={"tier": 2}, writer_pid=123, **extra)


def _postclose_write(folder, name, rows):
    content = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
    path = folder / name
    if name.endswith(".gz"):
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            stream.write(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _postclose_account(day):
    return {"read_status": "READY", "trade_date": day, "positions": {
        "000001": {"volume": 100, "entry_price": 10, "current_price": 11, "sellable_qty": 0}},
        "orders": [{"code": "000001", "action": "BUY", "price": 10, "volume": 100,
                    "timestamp": "2026-11-12T10:01:00"}]}


@pytest.mark.parametrize("selected", [
    ["2026-11-12"], ["2026-11-17"],
    ["2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17"],
])
def test_paper_projection_matches_full_history_with_all_filters(tmp_path, selected, _postclose_isolated_shadow_directory):
    folder = tmp_path / "logs/fusion_shadow"
    folder.mkdir(parents=True)
    for day in ("2026-11-12", "2026-11-13", "2026-11-16", "2026-11-18"):
        first = _postclose_row(day, observation_evidence={"cold": {"values": list(range(50))}})
        replay = _postclose_row(day, "000002", source="REPLAY_BACKFILL")
        replay["writer_pid"] = 0
        bad_price, bad_ts = _postclose_row(day, "000003"), _postclose_row(day, "000004")
        bad_price["price"], bad_ts["ts"] = float("nan"), float("inf")
        cross_date = _postclose_row(day, "000005")
        cross_date["trade_date"] = "2026-11-01"
        veto = _postclose_row(day, "000006")
        veto["fusion"] = {"tier": 3, "veto_reason": "保留否决"}
        rows = [first, _postclose_row(day, second=20), first, replay, bad_price, bad_ts, cross_date, veto,
                _postclose_row(day, "000007", price_only=True), [], {"ts": 0}]
        _postclose_write(folder, day + "_1.jsonl", rows)
        _postclose_write(folder, day + "_2.jsonl.gz", [first, _postclose_row(day, second=30)])
        with (folder / (day + "_1.jsonl")).open("a", encoding="utf-8") as stream:
            stream.write("{broken\n")
        corrupt = _postclose_write(folder, day + "_3.jsonl.gz", [_postclose_row(day, "000009")])
        corrupt.write_bytes(corrupt.read_bytes()[:-5])

    series, expected_errors = paper_follow.read_shadow_days(str(tmp_path), selected[-1])
    actual, errors = paper_follow._read_paper_observations(str(tmp_path), selected)
    assert errors == expected_errors > 0
    for day in selected:
        expected = build_cross_day(series, day)
        projection = [{key: row[key] for key in ("code", "name", "first_day", "first_ts", "reference")}
                      for row in expected]
        assert sorted(actual[day], key=lambda r: r["code"]) == sorted(projection, key=lambda r: r["code"])
        for account_day in (day, "2026-11-18"):
            assert paper_follow.build_paper_follow(_postclose_account(account_day), actual[day], day) == \
                   paper_follow.build_paper_follow(_postclose_account(account_day), expected, day)


def test_projection_releases_each_day_and_reads_history_once(monkeypatch):
    class Record(dict):
        pass

    class Evidence(dict):
        pass

    days = ["2026-11-12", "2026-11-13", "2026-11-16"]
    calls, refs, evidence_refs = [], [], []
    monkeypatch.setattr(paper_follow, "_shadow_files", lambda *a: [(day, [day]) for day in days])

    def group(paths, **kwargs):
        assert all(ref() is None for ref in refs), "previous raw day retained"
        assert all(ref() is None for ref in evidence_refs), "previous cold evidence retained"
        calls.append(paths[0])
        evidence = Evidence(cold_details={"quote": [1, 2, 3]})
        evidence_refs.append(weakref.ref(evidence))
        rows = [Record(_postclose_row(paths[0], second=i, observation_evidence=evidence)) for i in range(20)]
        refs.extend(weakref.ref(row) for row in rows)
        return {"000001": rows}, 1

    monkeypatch.setattr(paper_follow, "_group_shadow_day", group)
    results, errors = paper_follow._read_paper_observations("unused", days)
    assert calls == days and errors == 3
    assert all(ref() is None for ref in refs)
    assert all(ref() is None for ref in evidence_refs)
    assert results[days[0]][0] is results[days[-1]][0]
    assert [results[day][0]["first_day"] for day in days] == [days[0]] * 3


def test_iteration_uses_frozen_paper_inputs_before_replay(tmp_path, monkeypatch, _postclose_isolated_shadow_directory):
    from ats.fusion import iteration

    day = "2026-11-12"
    folder = tmp_path / "logs/fusion_shadow"
    folder.mkdir(parents=True)
    path = _postclose_write(folder, day + ".jsonl", [_postclose_row(day)])
    account = _postclose_account(day)
    monkeypatch.setattr(paper_follow, "read_paper_account", lambda root: account)
    monkeypatch.setattr(iteration, "summarize_result", lambda *args: {})
    monkeypatch.setattr(iteration, "_compare_production", lambda *args: {"available": False})
    monkeypatch.setattr("ats.fusion.liquidity_history.DailyLiquidityHistory", lambda: type(
        "Liquidity", (), {"status": "unavailable", "path": "isolated", "error": "", "asof": lambda *a: {}})())
    monkeypatch.setattr(paper_follow, "read_shadow_days", lambda *a: pytest.fail("full history retained"))

    class Replay:
        cache = {"000001": [1]}
        cfg = ReplayConfig(persist_context=False, use_production_history=False)

        def days(self):
            return [day]

        def run_day(self, *args, **kwargs):
            _postclose_write(folder, path.name, [_postclose_row(day, second=-20)])
            return ReplayResult(day=day, records=[], meta={})

    expected = paper_follow.build_paper_follow(account, build_cross_day({day: {"000001": [_postclose_row(day)]}}, day), day)
    output = run_iterations(days=[day], replay=Replay(), history_root=str(tmp_path),
                            output_root=str(tmp_path / "runs"), auto_close_day=day)
    with gzip.open(os.path.join(output["run_dir"], day + ".json.gz"), "rt", encoding="utf-8") as stream:
        artifact = json.load(stream)
    assert artifact["paper_follow"]["rows"] == expected["rows"]
    assert output["manifest"]["paper_source"]["shadow_bad_rows"] == 0
    assert output["manifest"]["status"] == "complete"
    assert str(iteration._completed_auto_close(tmp_path / "runs", day)) == output["run_dir"]


@pytest.mark.parametrize("compressed", [False, True])
def test_streaming_archive_preserves_exact_json_and_nonfinite(tmp_path, compressed):
    data = {"中文": [{"emoji": "📈", "nested": [1, None, True, "line\nfeed"]}] * 3000,
            "nonfinite": [float("nan"), float("inf"), -float("inf")], "float": -0.0}
    options = {"separators": (",", ":")} if compressed else {"indent": 2}
    expected = json.dumps(data, ensure_ascii=False, **options).encode("utf-8")
    path = str(tmp_path / ("output.json.gz" if compressed else "output.json"))
    _atomic_json(path, data, compressed)
    opener = gzip.open if compressed else open
    with opener(path, "rb") as stream:
        assert stream.read() == expected
    assert not os.path.exists(path + ".tmp")


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("failure", ["encoding", "fsync", "replace"])
def test_archive_failure_preserves_committed_file(tmp_path, monkeypatch, compressed, failure):
    from ats.fusion import iteration

    path = str(tmp_path / "result")
    _atomic_json(path, {"previous": 1}, compressed)
    previous = (tmp_path / "result").read_bytes()
    data = {"new": list(range(20000))}
    if failure == "encoding":
        data["bad"] = object()
    else:
        def fail(*args):
            raise OSError("injected " + failure)
        monkeypatch.setattr(iteration.os, failure, fail)
    with pytest.raises((TypeError, OSError)):
        _atomic_json(path, data, compressed)
    assert (tmp_path / "result").read_bytes() == previous


def test_streaming_archive_memory_budget_in_isolated_process(tmp_path):
    import subprocess
    import sys

    probe = r'''
import gzip, hashlib, json, sys, tracemalloc
from ats.fusion.iteration import _atomic_json
data = {"records": [{"text": "观察📈" * 128}] * 12000}
tracemalloc.start()
payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
_, full_peak = tracemalloc.get_traced_memory()
expected = hashlib.sha256(payload).hexdigest()
del payload
tracemalloc.stop()
tracemalloc.start()
_atomic_json(sys.argv[1], data, compressed=True)
_, stream_peak = tracemalloc.get_traced_memory()
tracemalloc.stop()
with gzip.open(sys.argv[1], "rb") as stream:
    assert hashlib.sha256(stream.read()).hexdigest() == expected
assert stream_peak < full_peak / 5, (stream_peak, full_peak)
print("MEMORY_RESULT=" + json.dumps([full_peak, stream_peak]))
'''
    result = subprocess.run([sys.executable, "-B", "-c", probe, str(tmp_path / "memory.json.gz")],
                            capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    assert "MEMORY_RESULT=" in result.stdout


@pytest.mark.parametrize("bad_index", [0, 1])
def test_paper_projection_failure_keeps_original_failed_manifest_phase(
        tmp_path, monkeypatch, _postclose_isolated_shadow_directory, bad_index):
    from ats.fusion import iteration

    days = ["2026-11-12", "2026-11-13"]
    folder = tmp_path / "logs/fusion_shadow"
    folder.mkdir(parents=True)
    for index, day in enumerate(days):
        row = _postclose_row(day)
        if index == bad_index:
            row["fusion"] = ["malformed nested evidence"]
        _postclose_write(folder, day + ".jsonl", [row])
    monkeypatch.setattr(paper_follow, "read_paper_account", lambda root: _postclose_account(days[-1]))
    monkeypatch.setattr(iteration, "summarize_result", lambda *args: {})
    monkeypatch.setattr(iteration, "_compare_production", lambda *args: {"available": False})
    monkeypatch.setattr("ats.fusion.liquidity_history.DailyLiquidityHistory", lambda: type(
        "Liquidity", (), {"status": "unavailable", "path": "isolated", "error": ""})())
    calls = []

    class Replay:
        cache = {"000001": [1]}
        cfg = ReplayConfig(persist_context=False, use_production_history=False)

        def days(self):
            return days

        def run_day(self, day, **kwargs):
            calls.append(day)
            return ReplayResult(day=day, records=[], meta={})

    with pytest.raises(AttributeError, match="get"):
        run_iterations(days=days, replay=Replay(), history_root=str(tmp_path),
                       output_root=str(tmp_path / "runs"))
    assert calls == days[:bad_index + 1]
    manifest_path = next((tmp_path / "runs").glob("*/manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
    assert len(manifest["completed"]) == bad_index
    assert [p.name for p in manifest_path.parent.glob("*.json.gz")] == [day + ".json.gz" for day in days[:bad_index]]


def test_paper_input_read_error_still_precedes_run_manifest(tmp_path, monkeypatch):
    from ats.fusion import iteration

    day = "2026-11-12"
    monkeypatch.setattr(paper_follow, "_shadow_files", lambda *args: [(day, ["isolated"])])
    monkeypatch.setattr(paper_follow, "read_paper_account", lambda root: _postclose_account(day))
    monkeypatch.setattr(paper_follow, "_group_shadow_day",
                        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("read failed")))
    replay = type("Replay", (), {"cache": {"000001": [1]},
        "cfg": ReplayConfig(persist_context=False, use_production_history=False), "days": lambda self: [day]})()
    with pytest.raises(OSError, match="read failed"):
        run_iterations(days=[day], replay=replay, history_root=str(tmp_path),
                       output_root=str(tmp_path / "runs"))
    assert not (tmp_path / "runs").exists()


def test_failed_iteration_releases_derived_cache_of_reusable_replay(tmp_path, monkeypatch):
    from pathlib import Path

    day = "2026-11-12"
    monkeypatch.setattr(paper_follow, "_shadow_files", lambda *args: [])
    monkeypatch.setattr("ats.fusion.liquidity_history.DailyLiquidityHistory", lambda: None)

    class Replay:
        cache = {"000001": [1]}
        cfg = ReplayConfig(persist_context=False, use_production_history=False)

        def __init__(self):
            self._day_cache = {}

        def days(self):
            return [day]

        def run_day(self, *args, **kwargs):
            self._day_cache[("000001", day)] = np.zeros(1024)
            raise RuntimeError("isolated failed replay")

    replay = Replay()
    with pytest.raises(RuntimeError, match="isolated failed replay"):
        run_iterations(days=[day], replay=replay, history_root=str(tmp_path),
                       output_root=str(tmp_path / "runs"), auto_close_day=day)
    assert not replay._day_cache
    manifest = json.loads(next(Path(tmp_path / "runs").glob("*/manifest.json")).read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
