import gzip
import io
import json
import os
import pickle
import threading
import time
import weakref
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest

from ats.fusion.replay_follow import compare_signal_streams, read_replay_follow


def stamp(day, hm):
    return time.mktime(time.strptime(day + " " + hm, "%Y-%m-%d %H:%M"))


def archive(root, name, day, records, fingerprint="same"):
    directory = root / name
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps({"status": "complete", "config_fingerprint": fingerprint, "engine_fingerprint": "engine1", "config": {"use_production_history": False, "persist_context": False, "state_path": "", "market_path": os.devnull},
        "completed": [{"day": day, "file": day + ".json.gz"}]}), encoding="utf-8")
    with gzip.open(directory / (day + ".json.gz"), "wt", encoding="utf-8") as stream:
        json.dump({"result": {"day": day, "records": records, "meta": {}}}, stream)
    return directory


def test_replay_tracks_across_compatible_runs_and_missing_signal_days(tmp_path):
    days = ["2026-10-28", "2026-10-29", "2026-10-30"]
    first = {"code": "000568", "ts": stamp(days[0], "10:00"), "entry": 10,
             "tier": 1, "patterns": ["逆势收复启动"]}
    directory = archive(tmp_path, "run1", days[0], [first])
    archive(tmp_path, "run2", days[1], [])
    archive(tmp_path, "run3", days[2], [], fingerprint="other")
    bars = np.zeros(6, dtype=[("time", "i8"), ("close", "f8")])
    bars["time"] = [stamp(days[0], "14:56"), stamp(days[0], "14:59"),
                    stamp(days[1], "14:56"), stamp(days[1], "14:59"),
                    stamp(days[2], "11:00"), stamp(days[2], "11:03")]
    bars["close"] = [10.5, 99, 11, 99, 12, 99]
    result = read_replay_follow([tmp_path], days[2], preferred_run=str(directory),
                                price_days=days, minute_cache={"000568": bars},
                                now_ts=stamp(days[2], "12:00"))
    assert set(result["sources"]) == set(days[:2])
    assert result["independent"] is True
    row = result["rows"][0]
    assert row["days"] == days
    assert row["last_price"] == 12
    assert row["status"] == "所选日仅行情采样"
    assert row["signal_status"] == "仅行情采样，当日信号未知"
    assert row["timeline"][-1]["signal_records"] == 0
    assert row["timeline"][-1]["price_source"] == "分钟缓存采样"


def test_replay_missing_and_incomplete_archives_are_explicit(tmp_path):
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "manifest.json").write_text('{"status":"running","completed":[]}', encoding="utf-8")
    result = read_replay_follow([tmp_path], "2026-10-30")
    assert result["status"] == "unavailable"
    assert result["rows"] == []


def test_replay_archive_read_can_be_cancelled(tmp_path):
    archive(tmp_path, "run", "2026-10-29", [])
    result = read_replay_follow([tmp_path], "2026-10-30", should_cancel=lambda: True)
    assert result["status"] == "cancelled"


def test_legacy_or_different_engine_runs_are_not_silently_mixed(tmp_path):
    first = archive(tmp_path, "first", "2026-10-28", [])
    second = archive(tmp_path, "second", "2026-10-29", [])
    path = second / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["engine_fingerprint"] = "different"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert set(read_replay_follow([tmp_path], "2026-10-30", str(first))["sources"]) == {"2026-10-28"}
    path = first / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["engine_fingerprint"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    result = read_replay_follow([tmp_path], "2026-10-30", str(first))
    assert set(result["sources"]) == {"2026-10-28"}
    assert "缺少版本指纹" in result["compatibility_note"]


def test_archive_using_production_history_is_not_labeled_independent(tmp_path):
    directory = archive(tmp_path, "run", "2026-10-29", [])
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["config"]["use_production_history"] = True
    path.write_text(json.dumps(manifest), encoding="utf-8")
    result = read_replay_follow([], "2026-10-30", str(directory))
    assert result["independent"] is False
    assert result["production_history"] is True
    manifest["config"]["use_production_history"] = False
    manifest["config"]["market_path"] = "logs/fusion_state/market_history.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert read_replay_follow([], "2026-10-30", str(directory))["independent"] is False


def test_malformed_replay_rows_are_reported_and_do_not_block_valid_data(tmp_path):
    day = "2026-10-29"
    valid = {"code": "000568", "ts": stamp(day, "10:00"), "entry": 10, "tier": 2}
    directory = archive(tmp_path, "valid", day, [valid, {"code": "000001", "ts": "invalid", "entry": 10}])
    result = read_replay_follow([], day, str(directory))
    assert [row["code"] for row in result["rows"]] == ["000568"]
    assert "1条回放记录无效" in result["errors"][0]


def test_same_day_future_replay_records_are_not_displayed(tmp_path):
    day = "2026-10-30"
    rows = [{"code": "000568", "ts": stamp(day, hm), "entry": price, "tier": 2}
            for hm, price in (("10:00", 10), ("14:00", 20))]
    directory = archive(tmp_path, "run", day, rows)
    result = read_replay_follow([], day, str(directory), now_ts=stamp(day, "12:00"))
    assert result["rows"][0]["last_price"] == 10
    assert "1条回放记录无效" in result["errors"][0]


def test_stream_comparison_requires_same_date_and_nearby_time():
    live = {"code": "000568", "first_day": "2026-10-29", "first_ts": stamp("2026-10-29", "10:00"), "reference": 10}
    replay = dict(live, first_ts=stamp("2026-10-29", "10:02"), reference=10.1)
    assert "价差+1.00%" in compare_signal_streams([live], [replay])["000568"]
    replay["first_ts"] = stamp("2026-10-29", "10:30")
    assert "未作同刻价格比较" in compare_signal_streams([live], [replay])["000568"]
    replay["first_day"] = "2026-10-30"
    assert "无共同记录日" in compare_signal_streams([live], [replay])["000568"]


def test_stream_comparison_uses_latest_shared_signal_day_not_price_only_day():
    live = {"code": "000568", "first_day": "2026-10-28", "timeline": [
        {"day": "2026-10-28", "first_ts": stamp("2026-10-28", "10:00"), "first_price": 10, "signal_records": 1},
        {"day": "2026-10-30", "first_ts": stamp("2026-10-30", "10:00"), "first_price": 11, "signal_records": 1}]}
    replay = {"code": "000568", "first_day": "2026-10-28", "timeline": [
        {"day": "2026-10-28", "first_ts": stamp("2026-10-28", "10:01"), "first_price": 10.1, "signal_records": 1},
        {"day": "2026-10-30", "first_ts": stamp("2026-10-30", "15:00"), "first_price": 12, "signal_records": 0}]}
    assert "2026-10-28" in compare_signal_streams([live], [replay])["000568"]
    assert "2026-10-30" not in compare_signal_streams([live], [replay])["000568"]
    replay["timeline"][-1]["signal_records"] = 1
    compared = compare_signal_streams([live], [replay])["000568"]
    assert "2026-10-28" in compared and "2026-10-30" in compared


def test_selected_run_replaces_overlap_even_if_old_manifest_was_touched(tmp_path):
    day = "2026-10-29"
    signal = {"code": "000568", "ts": stamp(day, "10:00"), "entry": 10, "tier": 2}
    old = archive(tmp_path, "old", day, [signal])
    other_day = "2026-10-28"
    archive(tmp_path, "nonoverlap", other_day, [{**signal, "ts": stamp(other_day, "10:00")}])
    fresh = archive(tmp_path, "fresh", day, [])
    os.utime(old / "manifest.json", (time.time() + 100, time.time() + 100))
    result = read_replay_follow([tmp_path], day, preferred_run=str(fresh))
    assert result["sources"][day] == str(fresh / (day + ".json.gz"))
    assert other_day in result["sources"]
    assert result["rows"][0]["last_day"] == other_day
    assert (old / (day + ".json.gz")).exists()


def test_replacement_day_with_bad_archive_does_not_revive_old_signals(tmp_path):
    day = "2026-10-29"
    archive(tmp_path, "old", day, [{"code": "000568", "ts": stamp(day, "10:00"), "entry": 10, "tier": 2}])
    fresh = archive(tmp_path, "fresh", day, [])
    (fresh / (day + ".json.gz")).write_bytes(b"broken")
    result = read_replay_follow([tmp_path], day, preferred_run=str(fresh))
    assert result["errors"] and not result["rows"]


def test_archive_projection_at_chunk_boundaries():
    from ats.fusion.replay_archive import ReplayArchiveReader

    class ShortReads(io.StringIO):
        def read(self, size=-1):
            return super().read(min(11, size))

    data = {"cold": {"ab": [12.31e-90, [{"path": '\\"中\n' * 90}], True, None]},
            "result": {"day": "2026-11-18", "ignored": [[float("inf"), -float("inf")]],
                       "records": [{"amount": 123.4}, {"text": '雪,}\"' * 42}]}}
    raw = json.dumps(data, ensure_ascii=True)
    reader = ReplayArchiveReader(ShortReads(raw))
    fields = {"result": {"records": lambda r: list(r.elements()), "day": None}}
    assert reader.select(fields) == {"result": {k: data["result"][k] for k in ("day", "records")}}
    assert not reader.peek()


def test_corrupt_gzip_trailer_does_not_publish_partial_follow_rows(tmp_path):
    from ats.fusion.replay_follow import read_replay_follow

    day = "2025-06-09"
    filename = day + ".json.gz"
    (tmp_path / "manifest.json").write_text(json.dumps({
        "status": "complete", "completed": [{"day": day, "file": filename}]}), encoding="utf-8")
    stamp = datetime.fromisoformat(day + "T10:00:00").timestamp()
    archive = {"result": {"day": day, "records": [
        {"code": "000001", "ts": stamp, "entry": 10, "tier": 2}]}}
    (tmp_path / filename).write_bytes(gzip.compress(json.dumps(archive).encode())[:-6])
    result = read_replay_follow([], day, str(tmp_path), now_ts=stamp + 60)
    assert result["rows"] == [] and result["sources"] == {}
    assert day in result["errors"][0]


@pytest.mark.parametrize("cold", ['[0,]', '{"first" 1}', r'{"bad":"\q"}', '[01]', '{"key":[1}'])
def test_archive_discards_objects_but_rejects_malformed_cold_json(cold):
    from ats.fusion.replay_archive import ReplayArchiveReader

    text = '{"keep":1,"cold":' + cold + '}'
    with pytest.raises(ValueError):
        ReplayArchiveReader(io.StringIO(text)).select({"keep": None})


def test_replay_archive_cache_invalidates_and_updates_price_samples(tmp_path, monkeypatch):
    from ats.fusion import replay_follow

    day = "2026-10-29"
    ts = stamp(day, "10:00")
    signal = {"code": "000001", "ts": ts, "tier": 2, "entry": 10.0,
              "observation_evidence": {"cold_notes": "earlier"}}
    run = archive(tmp_path, "run", day, [
        {**signal, "ts": ts + 30, "observation_evidence": {"cold_notes": "latest valid"}},
        signal,
        {**signal, "ts": ts + 40, "tier": "invalid", "observation_evidence": {"cold_notes": "invalid"}},
    ])
    bars = np.array([(ts + 60, 11.0), (ts + 120, 12.0), (ts + 180, 13.0)],
                    dtype=[("time", "int64"), ("close", "float64")])
    calls = []
    read = replay_follow._read_archive

    def counted(*args):
        calls.append(args[0])
        return read(*args)

    monkeypatch.setattr(replay_follow, "_read_archive", counted)
    cache = {}
    options = dict(price_days=[day], minute_cache={"000001": bars}, cache=cache)
    first = read_replay_follow([tmp_path], day, now_ts=ts + 180, **options)
    second = read_replay_follow([tmp_path], day, now_ts=ts + 360, **options)
    assert len(calls) == 1
    assert first["rows"][0]["last_price"] == 11.0
    row = second["rows"][0]
    assert row["last_price"] == 12.0
    assert row["timeline"][0]["observation_evidence"] == {"cold_notes": "latest valid"}
    assert row["timeline"][0]["signal_records"] == 2
    assert row["tier"] == 2

    path = run / (day + ".json.gz")
    path.write_bytes(b"bad archive")
    changed = read_replay_follow([tmp_path], day, now_ts=ts + 360, **options)
    assert len(calls) == 2
    assert changed["status"] == "unavailable" and not changed["rows"] and changed["errors"]


def test_minute_cache_simultaneous_cold_read_and_refresh(monkeypatch, tmp_path):
    from ats.fusion import replay

    path = tmp_path / "minutes.pkl"
    path.write_bytes(pickle.dumps({"data": {"000001": np.arange(64)}}))
    monkeypatch.setattr(replay, "_MINUTE_CACHE_ENTRY", None)
    entered, release = threading.Event(), threading.Event()
    calls, results = [], []

    def decode(stream):
        calls.append(stream.name)
        entered.set()
        assert release.wait(3)
        return pickle.load(stream)

    monkeypatch.setattr(replay, "pickle", SimpleNamespace(load=decode))
    threads = [threading.Thread(target=lambda: results.append(replay.load_minute_cache(path)))
               for _ in range(2)]
    try:
        threads[0].start()
        assert entered.wait(2)
        threads[1].start()
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(3)
    assert len(calls) == 1 and len(results) == 2
    assert results[0]["000001"] is results[1]["000001"]
    path.write_bytes(pickle.dumps({"data": {"000001": np.arange(128)}}))
    assert replay.load_minute_cache(path)["000001"].size == 128
    assert len(calls) == 2


def test_minute_cache_releases_old_pin_before_decode_and_last_pin_on_close(monkeypatch, tmp_path):
    from ats.fusion import replay

    path = tmp_path / "minutes.pkl"
    path.write_bytes(pickle.dumps({"data": {"000001": np.arange(64)}}))
    monkeypatch.setattr(replay, "_MINUTE_CACHE_ENTRY", None)
    pin = replay.retain_minute_cache()
    data = replay.load_minute_cache(path)
    old = weakref.ref(data["000001"])
    del data
    assert old() is not None
    path.write_bytes(pickle.dumps({"data": {"000001": np.arange(128)}}))

    def decode(stream):
        assert old() is None
        return pickle.load(stream)

    monkeypatch.setattr(replay, "pickle", SimpleNamespace(load=decode))
    fresh = weakref.ref(replay.load_minute_cache(path)["000001"])
    assert fresh() is not None
    del pin
    assert fresh() is None


def test_auto_replay_polls_after_settlement_until_archive_commits(monkeypatch):
    from ats.ui import fusion_ladder_dialog as ui

    day = "2026-11-18"
    clock, starts, calendar = [0], [], []
    current = datetime.fromisoformat(day + "T15:05:00")
    monkeypatch.setattr(ui, "datetime", SimpleNamespace(datetime=SimpleNamespace(now=lambda: current)))
    monkeypatch.setattr(ui, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ui, "get_effective_ats_trade_date", lambda now: (day, True, "2026-11-17"))
    monkeypatch.setattr(ui, "load_config_node", lambda key, default=None: default)
    closing = []
    monkeypatch.setattr(ui, "_CLOSING_DIALOGS", closing)

    class Dialog:
        _check_and_auto_settle_closing = ui.FusionLadderDialog._check_and_auto_settle_closing
        _maybe_auto_replay_after_close = ui.FusionLadderDialog._maybe_auto_replay_after_close
        _on_replay_failed = ui.FusionLadderDialog._on_replay_failed
        _on_replay_done = ui.FusionLadderDialog._on_replay_done
        _is_closing = False
        _last_auto_settle_day = day
        _auto_replay_day = ""
        _auto_replay_retry = ("", 0.0)
        _worker = object()
        _result = None
        ready = False

        def __init__(self):
            button = SimpleNamespace(setEnabled=lambda *_: None)
            self.btn_run = self.btn_focus = self.btn_iteration = button
            self.lbl_status = SimpleNamespace(setStyleSheet=lambda *_: None)
            self.cmb_day = SimpleNamespace(currentText=lambda: day)
            self.cmb_replay_day = SimpleNamespace(findText=lambda _: 0 if self.ready else -1,
                                                   setCurrentIndex=lambda *_: None)

        def _refresh_replay_days(self):
            calendar.append(day)

        def _start_worker(self, focus, auto_close_day):
            starts.append(auto_close_day)
            self._worker = SimpleNamespace(auto_close_day=auto_close_day)
            return True

        def sender(self):
            return self._worker

        def _set_status(self, message):
            pass

    dlg = Dialog()
    dlg._check_and_auto_settle_closing()
    assert not calendar and not starts
    dlg._worker = None
    closing.append(SimpleNamespace(_worker=SimpleNamespace(auto_close_day=day)))
    dlg._check_and_auto_settle_closing()
    assert not calendar and not starts
    closing.clear()
    dlg._check_and_auto_settle_closing()
    assert calendar == [day]
    dlg.ready = True
    clock[0] = 61
    dlg._check_and_auto_settle_closing()
    assert starts == [day] and not dlg._auto_replay_day
    dlg._on_replay_failed("fsync")
    dlg._worker = None
    clock[0] = 120
    dlg._check_and_auto_settle_closing()
    assert starts == [day] and not dlg._auto_replay_day
    clock[0] = 122
    dlg._check_and_auto_settle_closing()
    assert starts == [day, day]
    # A closing dialog still receives and acknowledges a committed archive.
    dlg._is_closing = True
    dlg._on_replay_done(SimpleNamespace(day=day, meta={"iteration_dir": "committed"}))
    assert dlg._auto_replay_day == day
    dlg._is_closing = False
    dlg._worker = None
    clock[0] = 300
    dlg._check_and_auto_settle_closing()
    assert starts == [day, day]


def test_auto_replay_worker_persists_success_after_archive_only(monkeypatch, tmp_path):
    from ats.fusion import iteration
    from ats.ui import fusion_ladder_dialog as ui

    day = "2026-11-18"
    result = SimpleNamespace(day=day, meta={})
    events = []
    monkeypatch.setattr(iteration, "_iteration_output_root", lambda: str(tmp_path))
    monkeypatch.setattr(ui, "DayReplay", lambda **_: SimpleNamespace(cache=True, days=lambda: [day]))
    monkeypatch.setattr(ui, "save_config_node", lambda key, value: not events.append(("saved", key, value)))
    monkeypatch.setattr(iteration, "render_iteration", lambda output: "report")

    class Worker:
        run = ui.ReplayWorker.run
        _run_replay = ui.ReplayWorker._run_replay
        _save_auto_replay_day = ui.ReplayWorker._save_auto_replay_day
        isInterruptionRequested = staticmethod(lambda: False)
        done = SimpleNamespace(emit=lambda row: events.append(("done", row.meta["iteration_dir"])))
        failed = SimpleNamespace(emit=lambda message: events.append(("failed", message)))
        top_n, step, cuts_mode = 100, 1, "fixed"
        focus, history_root, iterate = [], "", False

    worker = Worker()
    worker.day = worker.auto_close_day = day

    def failed_archive(**_):
        raise OSError("fsync")

    monkeypatch.setattr(iteration, "run_iterations", failed_archive)
    worker.run()
    assert events == [("failed", "OSError: fsync")]
    events.clear()
    monkeypatch.setattr(iteration, "run_iterations",
                        lambda **_: {"last_result": result, "run_dir": "committed"})
    worker.run()
    assert events == [("saved", "fusion_last_auto_replay_day", day), ("done", "committed")]


def test_auto_replay_contention_and_recovery_skip_minute_decode(monkeypatch, tmp_path):
    from ats.fusion import iteration
    from ats.ui import fusion_ladder_dialog as ui
    from ats.ui.styles import _config_process_lock

    day = "2026-11-18"
    events = []
    monkeypatch.setattr(iteration, "_iteration_output_root", lambda: str(tmp_path))
    monkeypatch.setattr(ui, "save_config_node", lambda *args: False)

    class Worker:
        run = ui.ReplayWorker.run
        _save_auto_replay_day = ui.ReplayWorker._save_auto_replay_day
        auto_close_day = day
        isInterruptionRequested = staticmethod(lambda: False)
        already_archived = SimpleNamespace(emit=lambda *args: events.append(("archived", *args)))
        failed = SimpleNamespace(emit=lambda message: events.append(("failed", message)))
        auto_close_deferred = SimpleNamespace(emit=lambda day: events.append(("deferred", day)))

        def _run_replay(self, output_root):
            raise AssertionError("duplicate replay")

    worker = Worker()
    with _config_process_lock(str(tmp_path / ".auto-close"), timeout_ms=0):
        contender = threading.Thread(target=worker.run)
        contender.start()
        contender.join(3)
        assert not contender.is_alive()
    assert events == [("deferred", day)]
    events.clear()

    directory = archive(tmp_path, "20261118_150000_committed", day, [])
    manifest = directory / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data.update(auto_close_day=day, status="running")
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert iteration._completed_auto_close(tmp_path, day) is None
    data["status"] = "complete"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    worker.run()
    assert events == [("archived", day, str(directory))]


def test_read_replay_follow_handles_ramdisk_resolve_winerror1(tmp_path, monkeypatch):
    from pathlib import Path
    import sys_utils
    from ats.fusion.replay_follow import read_replay_follow

    day = "2026-06-18"
    ts = datetime.strptime(f"{day} 10:00:00", "%Y-%m-%d %H:%M:%S").timestamp()
    run1 = archive(tmp_path, "run_ram1", day, [{"code": "600000", "ts": ts, "entry": 10.0, "tier": 2}])
    archive(tmp_path, "run_ram2", day, [{"code": "600001", "ts": ts, "entry": 12.0, "tier": 2}])

    def raise_winerror1(self, strict=False):
        raise OSError(1, "Incorrect function", str(self))

    monkeypatch.setattr(Path, "resolve", raise_winerror1)
    assert sys_utils.safe_resolve_path(run1) == run1.absolute()

    res = read_replay_follow([tmp_path], day, preferred_run=str(run1), now_ts=ts + 60)
    assert res["status"] == "ready"
    assert [row["code"] for row in res["rows"]] == ["600000"]
    assert res["run_dir"] == str(run1.absolute())
