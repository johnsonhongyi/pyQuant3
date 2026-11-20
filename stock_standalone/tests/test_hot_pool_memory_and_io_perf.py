# -*- coding: utf-8 -*-
import json
import os
import time
import threading
import numpy as np
import pytest

from ats.fusion import hot_pool as hp
from ats.fusion import hot_pool_history as hph
from ats.fusion import paper_follow, replay
from ats.ui import hot_pool_enrichment as hpe
from ats.ui import hot_pool_retained as hpr


def test_hot_pool_unbounded_logs_capped_when_notifications_disabled():
    state = hp.HotPoolState()
    state.notifications_enabled = False
    state.current_trade_date = "2026-11-13"
    ts = 1763010000.0
    for i in range(650):
        st = hp.StockSeatState(code=f"{i+1:06d}", trade_date="2026-11-13", seat="TREND_WATCH")
        state._transition_seat(st, "CORE_LEADER", ts + i, "test", 10.0)
        state._evict_stock(st, ts + i + 0.1, "test_evict", 9.8)
    for i in range(300):
        state.step_frame("2026-11-13", ts - 10 - i, {}, lambda c, d: {})
    assert len(state.events_log) <= 500
    assert len(state.alerts_log) <= 300
    assert len(state.late_frame_audit_log) <= 200


def test_load_and_save_hot_pool_cache_and_fast_header_check(tmp_path, monkeypatch):
    state = hp.HotPoolState()
    state.current_trade_date = "2026-11-13"
    state.last_valid_ts = 1763010000.0
    state.seats["000001"] = hp.StockSeatState(code="000001", trade_date="2026-11-13", seat="TREND_WATCH", price=10.5)
    state.sector_engine._price_windows = {"000001": [(state.last_valid_ts, 10.5, 1.0)]}
    state.quote_volume_windows = {"000001": [(state.last_valid_ts, 100.0)]}
    state.quote_volume_references = {"000001": [[state.last_valid_ts], [100.0]]}
    state.local_turnover_state = {"000001": {"last_ts": state.last_valid_ts, "points": [[1, 2]]}}
    assert hp.save_hot_pool_state(state, str(tmp_path))
    fingerprints={path.name:(path.stat().st_size,path.stat().st_mtime_ns) for path in tmp_path.iterdir()}
    assert hp.save_hot_pool_state(state, str(tmp_path))
    assert fingerprints == {path.name:(path.stat().st_size,path.stat().st_mtime_ns) for path in tmp_path.iterdir()}

    loaded_1 = hp.load_hot_pool_state("2026-11-13", str(tmp_path))
    loaded_2 = hp.load_hot_pool_state("2026-11-13", str(tmp_path))
    assert loaded_1 is not None and loaded_2 is not None
    assert loaded_1.seats["000001"].price == 10.5
    assert loaded_2.seats["000001"].price == 10.5
    for loaded in (loaded_1, loaded_2):
        assert loaded.sector_engine._price_windows
        assert loaded.quote_volume_windows and loaded.quote_volume_references
        assert loaded.local_turnover_state
    loaded_1.seats["000001"].price = 999
    loaded_1.local_turnover_state["000001"]["points"].append([3, 4])
    fresh = hp.load_hot_pool_state("2026-11-13", str(tmp_path))
    assert fresh.seats["000001"].price == 10.5
    assert fresh.local_turnover_state["000001"]["points"] == [[1, 2]]
    hp.load_hot_pool_ui_state("2026-11-13", str(tmp_path))
    with monkeypatch.context() as scoped:
        scoped.setattr(hp.json, "loads", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unchanged UI reparsed")))
        assert hp.load_hot_pool_ui_state("2026-11-13", str(tmp_path)).quote_volume_windows == {}

    # 时间戳回退仍被拦截
    older = hp.HotPoolState()
    older.current_trade_date = "2026-11-13"
    older.last_valid_ts = 1763000000.0
    assert not hp.save_hot_pool_state(older, str(tmp_path))


def test_enrich_and_retained_overlay_zero_deepcopy_reuse():
    state = hp.HotPoolState()
    state.current_trade_date = "2026-11-13"
    state.last_valid_ts = 1763010000.0
    for i in range(10):
        code = f"{i+1:06d}"
        state.seats[code] = hp.StockSeatState(
            code=code, trade_date="2026-11-13", seat="TREND_WATCH",
            price=10.0 + i, last_valid_ts=1763010000.0,
            evidence={"last_quote_ts": 1763010000.0, "structure_strength": {"score": 80.0}},
        )
    shared_obs = [{"trade_date": "2026-11-13", "last_ts": 1763010000.0, "score": 80.0}]
    state.observation_history["000005"] = shared_obs

    rows = {
        "000001": {
            "ts": 1763010500.0,
            "price": 11.5,
            "percent": 5.0,
            "amount_yuan": 2e8,
            "source": "sina_readonly_retained",
            "trade_date": "2026-11-13",
            "freshness": "retained_not_realtime",
        }
    }
    overlaid = hpr.overlay(state, rows)
    assert overlaid is not state
    assert overlaid.seats["000001"].evidence["retained_quote"]["price"] == 11.5
    # 未更新股票零拷贝复用
    assert overlaid.seats["000002"] is state.seats["000002"]
    assert overlaid.observation_history["000005"] is shared_obs


def test_compact_strength_strips_bloat():
    hist = {}
    strength = {
        "stage": "TREND_HOLD",
        "score": 88.0,
        "qualified": True,
        "vwap_supported": True,
        "points": [[1, 2, 3]],
        "local_turnover": {
            "direction_amount_yuan": 1e7,
            "points": [[1, 2, 3]],
            "definition": "very long text" * 20,
        },
    }
    hph.record_strength(hist, "000001", "2026-11-13", 1763010000.0, 10.0, strength, "live")
    saved = hist["000001"][0]["strength"]
    assert "points" not in saved
    assert "points" not in saved["local_turnover"]
    assert "definition" not in saved["local_turnover"]
    assert saved["local_turnover"]["direction_amount_yuan"] == 1e7


def test_load_minute_cache_shares_underlying_arrays(tmp_path):
    import pickle
    p = tmp_path / "minute_kline_cache.pkl"
    arr = np.zeros(2, dtype=[("ts", "i8"), ("close", "f8")])
    with open(p, "wb") as f:
        pickle.dump({"data": {"000001": arr}}, f)
    c1 = replay.load_minute_cache(str(p))
    c2 = replay.load_minute_cache(str(p))
    assert c1["000001"] is c2["000001"]
    # 浅层 dict 隔离：弹出 c1 不会影响 c2
    c1.pop("000001")
    assert "000001" in c2


def test_read_shadow_days_keeps_all_dates_and_cold_fields(tmp_path):
    log_dir = tmp_path / "logs" / "fusion_shadow"
    log_dir.mkdir(parents=True)
    for d in range(1, 21):
        day = f"2026-10-{d:02d}"
        rec = {
            "code": "000001",
            "ts": 1760000000.0 + d,
            "observation_evidence": {"huge": [1] * 100},
            "track": {"huge": [2] * 100},
        }
        (log_dir / f"{day}.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    series, errors = paper_follow.read_shadow_days(str(tmp_path), "2026-10-20")
    assert errors == 0
    assert len(series) == 20
    assert "2026-10-01" in series
    row = series["2026-10-20"]["000001"][0]
    assert row["observation_evidence"] == {"huge": [1] * 100}
    assert row["track"] == {"huge": [2] * 100}


def test_public_snapshot_is_detached_and_busy_failure_retries_latest(tmp_path, monkeypatch):
    assert hp.flush_hot_pool_saves()
    state = hp.HotPoolState()
    state.current_trade_date = "2026-11-13"
    state.last_valid_ts = 1763010000.0
    state.observation_history = {"000001": [{"supported_buckets": [1], "changes": [{"stage": "A"}]}]}
    snapshot = state.to_dict()
    state.observation_history["000001"][0]["supported_buckets"].append(2)
    state.observation_history["000001"][0]["changes"][0]["stage"] = "B"
    assert snapshot["observation_history"]["000001"][0] == {"supported_buckets": [1], "changes": [{"stage": "A"}]}
    entered, release = threading.Event(), threading.Event()
    written = []
    from ats.snapshot_codec import client, thaw
    real_write = client.request

    def write(frozen, codec, *args, **kwargs):
        written.append(thaw(frozen, codec))
        if len(written) == 1:
            entered.set()
            assert release.wait(5)
            return {"success": False, "error": "simulated slow disk"}
        return real_write(frozen, codec, *args, **kwargs)

    monkeypatch.setattr(client, "request", write)
    # The async path freezes without allocating to_dict copies.
    monkeypatch.setattr(state, "to_dict", lambda: (_ for _ in ()).throw(AssertionError("large detached copy")))
    hp.save_hot_pool_state_async(state, str(tmp_path))
    first = hp._last_save_future
    try:
        assert entered.wait(5)
        with state._state_lock:
            state.last_valid_ts += 1
            state.observation_history["000001"][0]["supported_buckets"].append(3)
        hp.save_hot_pool_state_async(state, str(tmp_path))
        assert len(hp._pending_hot_pool_saves) == 1
    finally:
        release.set()
    assert first.result(timeout=5) is False
    assert hp.flush_hot_pool_saves()
    saved = hp.load_hot_pool_state(state.current_trade_date, str(tmp_path))
    assert saved.last_valid_ts == state.last_valid_ts
    assert saved.observation_history["000001"][0]["supported_buckets"] == [1, 2, 3]
    assert written[0]["observation_history"]["000001"][0]["supported_buckets"] == [1, 2]
    # History changes at the same quote timestamp must also be committed.
    state.observation_history["000001"][0]["changes"].append({"stage": "C"})
    hp.save_hot_pool_state_async(state, str(tmp_path))
    assert hp.flush_hot_pool_saves()
    assert hp.load_hot_pool_state(state.current_trade_date, str(tmp_path)).observation_history["000001"][0]["changes"][-1] == {"stage": "C"}


@pytest.mark.parametrize("phase", ["projection", "encoding"])
def test_snapshot_freeze_retries_mutation_without_holding_owner_lock(monkeypatch, phase):
    from ats import snapshot_codec as codec
    state = hp.HotPoolState()
    state.current_trade_date = "2026-11-13"
    state.last_valid_ts = 1
    state.observation_history = {"000001": [{"first_ts": 1, "last_ts": 1}]}
    original = codec.marshal.dumps if phase == "encoding" else state._snapshot_dict
    calls = []
    def capture(*args):
        if not calls:
            calls.append(True)
            def mutate():
                with state._state_lock:
                    state.last_valid_ts = 2
                    state.observation_history["000001"][0]["last_ts"] = 2
            worker = threading.Thread(target=mutate)
            worker.start()
            worker.join(1)
            assert not worker.is_alive(), "encoding still holds owner lock"
        return original(*args)
    if phase == "encoding":
        monkeypatch.setattr(codec.marshal, "dumps", capture)
    else:
        monkeypatch.setattr(state, "_snapshot_dict", capture)
    frozen, kind, metrics = codec.freeze_state(state)
    captured = codec.thaw(frozen, kind)
    assert metrics["retries"] == 1
    assert captured["last_valid_ts"] == captured["observation_history"]["000001"][0]["last_ts"] == 2


def test_split_checkpoint_keeps_full_history_and_projection_equivalence(tmp_path, monkeypatch):
    from ats import snapshot_codec as codec
    from ats.ui.hot_pool_presenter import presentation, details
    state = hp.HotPoolState()
    state.current_trade_date = "2026-11-13"
    state.last_valid_ts = time.time()
    state.seats["000001"] = hp.StockSeatState(code="000001",trade_date=state.current_trade_date,seat="NONE")
    state.observation_history = {"000001": [
        dict(trade_date="2026-11-12", first_ts=1, last_ts=2, last_price=10, score=70, stage="RECLAIM",
             supported_buckets=[1,2], supported_bars=2, changes=[dict(ts=1,stage="RECLAIM")],
             strength=dict(score=70,stage="RECLAIM")),
        dict(trade_date="2026-11-13", first_ts=3, last_ts=4, last_price=11, score=80, stage="TREND_HOLD",
             supported_buckets=[3,4], supported_bars=2, changes=[dict(ts=4,stage="TREND_HOLD")],
             strength=dict(score=80,stage="TREND_HOLD",local_turnover={},daily_turnover={}))]}
    assert hp.save_hot_pool_state(state,str(tmp_path))
    restored=hp.load_hot_pool_state(state.current_trade_date,str(tmp_path))
    view=hp.load_hot_pool_ui_state(state.current_trade_date,str(tmp_path))
    assert restored.observation_history == state.observation_history
    assert "supported_buckets" not in view.observation_history["000001"][0]
    full_info=presentation(restored.seats["000001"],restored.observation_history["000001"],state.last_valid_ts)
    ui_info=presentation(view.seats["000001"],view.observation_history["000001"],state.last_valid_ts)
    assert full_info == ui_info
    assert details(view.seats["000001"],view.observation_history["000001"],ui_info,True) == details(restored.seats["000001"],restored.observation_history["000001"],full_info,True)
    manifest=tmp_path/('hot_pool_'+state.current_trade_date+'.json')
    committed=manifest.read_bytes()
    replace=__import__('ats.persistence_lock',fromlist=['replace_with_retry']).replace_with_retry
    from ats import persistence_lock
    def fail_manifest(source,target):
        if str(target)==str(manifest):
            raise OSError("manifest commit interrupted")
        return replace(source,target)
    data=state.to_dict()
    data["last_valid_ts"] += 1
    with monkeypatch.context() as scoped:
        scoped.setattr(persistence_lock,'replace_with_retry',fail_manifest)
        import pytest
        with pytest.raises(OSError):
            codec.commit_snapshot(data,str(tmp_path),True)
    assert manifest.read_bytes()==committed
    assert hp.load_hot_pool_state(state.current_trade_date,str(tmp_path)).last_valid_ts==state.last_valid_ts


def test_close_commits_last_frame_before_interval(tmp_path):
    from ats.fusion.shadow import FusionShadow
    shadow = FusionShadow(config={"enabled": False}, root=str(tmp_path))
    shadow.hot_pool.current_trade_date = "2026-11-13"
    shadow.hot_pool.last_valid_ts = 1763010000.0
    shadow.hot_pool.seats["000001"] = hp.StockSeatState(code="000001", trade_date="2026-11-13", price=12.0)
    shadow.close()
    assert hp.load_hot_pool_state("2026-11-13", shadow._log_dir).seats["000001"].price == 12.0


def test_close_recovers_timed_out_writer_and_older_ram_mirror(tmp_path, monkeypatch):
    from concurrent.futures import Future
    from ats.fusion.shadow import FusionShadow
    from ats.snapshot_codec import commit_snapshot

    shadow = FusionShadow(config={"enabled": False}, root=str(tmp_path))
    state = shadow.hot_pool
    day = state.current_trade_date = "2026-11-13"
    state.last_valid_ts = 1763010000.0
    state.observation_history = {"000001": [{"changes": [{"stage": "A"}]}]}
    old_state = state.to_dict()
    ram = str(tmp_path / "ram")
    local = shadow._log_dir
    writer = Future()
    monkeypatch.setattr(hp, "_resolve_hot_pool_dirs", lambda *_: (ram, local))
    monkeypatch.setattr(hp, "_last_save_future", writer)
    monkeypatch.setattr(hp, "_pending_hot_pool_saves", {})
    monkeypatch.setattr(hp, "_ACTIVE_RAM_LOCAL_PAIRS", {})
    monkeypatch.setattr(hp, "HOT_POOL_SHUTDOWN_TIMEOUT", 0.05)

    # New history can arrive without advancing the last quote time.
    state.observation_history["000001"][0]["changes"].append({"stage": "B"})
    shadow.close()
    assert not writer.done()
    assert hp.load_hot_pool_state(day, local).observation_history == state.observation_history

    # The old writer finishes later, but its captured frame is older.
    assert not commit_snapshot(old_state, local, True, captured_ns=1)["success"]
    assert commit_snapshot(old_state, ram, True, captured_ns=1)["success"]
    assert hp._mirror_hot_pool_to_local(ram, local, day)
    hp._LOADED_HOT_POOL_CACHE.clear()
    assert hp.load_hot_pool_state(day, local).observation_history == state.observation_history


def test_failed_exit_mirror_preserves_previous_checkpoint(tmp_path, monkeypatch):
    from ats import persistence_lock, snapshot_codec

    state = hp.HotPoolState()
    day = state.current_trade_date = "2026-11-13"
    state.last_valid_ts = 1763010000.0
    local = str(tmp_path / "local")
    ram = str(tmp_path / "ram")
    assert snapshot_codec.commit_snapshot(state.to_dict(), local, True, captured_ns=1)["success"]
    state.last_valid_ts += 1
    assert snapshot_codec.commit_snapshot(state.to_dict(), ram, True, captured_ns=2)["success"]
    monkeypatch.setattr(hp, "_last_save_future", None)
    monkeypatch.setattr(hp, "_pending_hot_pool_saves", {})
    monkeypatch.setattr(hp, "_ACTIVE_RAM_LOCAL_PAIRS", {(local, day): (ram, local, day)})
    replace = persistence_lock.replace_with_retry

    def replace_without_manifest(src, dst):
        if os.path.basename(dst) == f"hot_pool_{day}.json":
            raise OSError("injected manifest replace failure")
        replace(src, dst)

    with monkeypatch.context() as scoped:
        scoped.setattr(persistence_lock, "replace_with_retry", replace_without_manifest)
        assert hp.flush_hot_pool_saves() is False
    assert hp.load_hot_pool_state(day, local).last_valid_ts == state.last_valid_ts - 1
    assert hp.flush_hot_pool_saves() is True
    assert hp.load_hot_pool_state(day, local).last_valid_ts == state.last_valid_ts


def test_full_history_keeps_first_observation_extrema_and_uses_less_memory(tmp_path, monkeypatch):
    from ats.fusion.cross_day import build_cross_day
    from ats.fusion.shadow_io import read_paths
    day = "2026-11-13"
    stamp = time.mktime(time.strptime(day + " 10:00:00", "%Y-%m-%d %H:%M:%S"))
    folder = tmp_path / "logs" / "fusion_shadow"
    folder.mkdir(parents=True)
    path = folder / (day + "_1.jsonl")
    evidence = dict(role="observation_only", freshness="same_day",
                    early_signals={"sig_launch": dict(value=1, freshness="same_day")},
                    retained_detail={str(i): list(range(10)) for i in range(20)})
    with path.open("w", encoding="utf-8") as stream:
        for i in range(5001):
            row = dict(code="000001", ts=stamp + i, trade_date=day, price=9.0 if i == 1 else 12.0 if i == 2 else 10.0,
                       fusion={"tier": 1}, writer_pid=123, observation_evidence=evidence if i == 0 else {"detail": evidence},
                       track={"stage": "ENTERED"})
            stream.write(json.dumps(row) + "\n")
    plain, errors = read_paths([str(path)])
    expected = build_cross_day({day: {"000001": plain}}, day)
    del plain
    series, errors = paper_follow.read_shadow_days(str(tmp_path), day)
    assert not errors and len(series[day]["000001"]) == 5001
    assert build_cross_day(series, day) == expected
    assert expected[0]["first_ts"] == stamp
    assert expected[0]["high"] == 12 and expected[0]["low"] == 9
    # 并行运行的异步写线程也会被 tracemalloc 计入；隔离进程只衡量这两条读取路径。
    import subprocess
    import sys
    probe = '''
import json, sys, tracemalloc
from ats.fusion.shadow_io import read_paths
from ats.fusion.paper_follow import read_shadow_days
tracemalloc.start()
plain, errors = read_paths([sys.argv[1]])
plain_bytes = tracemalloc.get_traced_memory()[0]
assert not errors
del plain
tracemalloc.stop()
tracemalloc.start()
series, errors = read_shadow_days(sys.argv[2], sys.argv[3])
packed_bytes = tracemalloc.get_traced_memory()[0]
assert not errors and len(series[sys.argv[3]]["000001"]) == 5001
tracemalloc.stop()
print("MEMORY_RESULT=" + json.dumps([plain_bytes, packed_bytes]))
'''
    from sys_utils import get_app_root
    proc = subprocess.run([sys.executable, "-B", "-c", probe, str(path), str(tmp_path), day],
                          cwd=get_app_root(), capture_output=True, text=True, encoding="utf-8", timeout=120, check=True)
    result_line = next(line for line in proc.stdout.splitlines() if line.startswith("MEMORY_RESULT="))
    plain_bytes, packed_bytes = json.loads(result_line.split("=", 1)[1])
    assert packed_bytes < plain_bytes / 2
    print(f"history_rows=5001 plain_heap={plain_bytes} packed_heap={packed_bytes}")
    from ats.ui import fusion_ladder_dialog as ui
    monkeypatch.setattr(ui, "_resolve_day_file", lambda day: str(path))
    monkeypatch.setattr(ui, "_resolved_day_paths", lambda path, day: [path])
    monkeypatch.setattr(ui, "_shadow_retention_records", lambda: 500)
    monkeypatch.setattr(ui, "name_of", lambda code: "test")
    live = ui.load_live_series(day, allow_fallback=False)
    assert len(live["000001"]) == 5001
    assert live["000001"][0]["ts"] == stamp


def test_checkpoint_writes_only_new_bytes_and_keeps_full_log(tmp_path, monkeypatch):
    from ats.fusion import shadow_writer
    import builtins
    real_open = builtins.open
    body_bytes = [0]

    class CountingFile:
        def __init__(self, stream):
            self.stream = stream
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.stream.close()
        def __getattr__(self, name):
            return getattr(self.stream, name)
        def write(self, data):
            count = self.stream.write(data)
            body_bytes[0] += count
            return count

    def counted_open(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if mode == "ab" and str(tmp_path / "local") in os.fspath(path):
            return CountingFile(stream)
        return stream

    monkeypatch.setattr(builtins, "open", counted_open)
    monkeypatch.setattr(shadow_writer, "ram_directory", lambda directory: str(tmp_path / "ram"))
    monkeypatch.setattr(shadow_writer, "_register", lambda writer: None)
    monkeypatch.setattr(shadow_writer.shutil, "copyfileobj", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("rewrote old prefix")))
    writer = shadow_writer.ShadowWriter(str(tmp_path / "local"), "2026-11-13")
    line = "x" * 79 + "\n"
    for _ in range(2000):
        writer.write(line)
    writer.close()
    assert open(writer.local, "rb").read() == (line * 2000).encode()
    assert body_bytes[0] == 160000
    print(f"new_log_bytes=160000 actual_body_write_bytes={body_bytes[0]} amplification=1.0")


def test_track_consumer_decodes_each_packed_row_once(monkeypatch):
    from types import SimpleNamespace
    from ats.ui import fusion_ladder_dialog as ui
    from ats.fusion.shadow_io import PackedShadowRecord
    day = "2026-10-30"
    stamp = time.mktime(time.strptime(day + " 10:00:00", "%Y-%m-%d %H:%M:%S"))
    rows = [dict(code="000001", ts=stamp+i*60, price=10.+i/10, pct=1.+i,
                 fusion={"tier": 2}, name="test") for i in range(4)]
    dialog = SimpleNamespace(_resolve_name=lambda code, row: row.get("name"))
    monkeypatch.setattr(ui, "today_str", lambda: "2026-11-13")
    monkeypatch.setattr(ui, "load_live_series", lambda *a, **kw: {"000001": rows})
    expected = ui.FusionLadderDialog._track_entries_from_shadow(dialog, day)
    packed = [PackedShadowRecord(json.dumps(row), row) for row in rows]
    calls = []
    original = PackedShadowRecord.decode
    def decode(row):
        calls.append(row)
        return original(row)
    monkeypatch.setattr(PackedShadowRecord, "decode", decode)
    monkeypatch.setattr(ui, "load_live_series", lambda *a, **kw: {"000001": packed})
    assert ui.FusionLadderDialog._track_entries_from_shadow(dialog, day) == expected
    assert len(calls) == len(packed)
