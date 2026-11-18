# -*- coding: utf-8 -*-
"""Verification tests for TK/HDF/Strategy performance optimization Batches 1a, 1b, 1c, 2, and 3."""
import ast
from collections import deque
import ctypes
import datetime
import json
import os
import queue
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from JSONData import tdx_hdf5_api as h5a
from stock_live_strategy import StockLiveStrategy

ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=8)
def _source_tree(rel_path: str):
    return ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))


def _extract_method(rel_path: str, cls_name: str, method_name: str, **extra):
    cls = next(
        n for n in _source_tree(rel_path).body
        if isinstance(n, ast.ClassDef) and n.name == cls_name
    )
    fn = next(
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == method_name
    )
    fn = ast.FunctionDef(
        name=fn.name,
        args=fn.args,
        body=fn.body,
        decorator_list=[],
        returns=fn.returns,
        type_comment=None,
    )
    ast.fix_missing_locations(fn)
    ns = {"pd": pd, "time": time, "threading": threading, "datetime": datetime, "logger": Mock()}
    ns.update(extra)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), rel_path, "exec"), ns)
    return ns[method_name]


def _make_strategy_harness():
    s = StockLiveStrategy.__new__(StockLiveStrategy)
    s._lock = threading.RLock()
    s._inflight_code_slots = {}
    s._inflight_slot_meta = {}
    s._pending_manual_codes = set()
    s._pending_manual_scans = {}
    s._is_checking_resamples = set()
    s._monitored_stocks = {}
    s._data_exception_lock = threading.Lock()
    s._data_exceptions = {}
    s._data_check_rounds = 0
    s.max_fetch_kline = 30
    s.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="TestLeaf")
    s._coord_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="TestCoord")
    s.db_queue = queue.Queue()
    s.trading_logger = Mock()
    s.realtime_service = None
    s._open_trades_cache = []
    s._fusion_ensure_rs_map = lambda: None
    s._fusion = None
    s.pattern_detector = None
    return s


def _make_sample_df(codes=("600000",)):
    return pd.DataFrame(
        {
            "code": list(codes),
            "name": [f"Stock_{c}" for c in codes],
            "trade": [10.0 + i for i, _ in enumerate(codes)],
            "percent": [1.5 for _ in codes],
        },
        index=list(codes),
    )


def _make_monitored_entry(code: str, resample: str = "d", added_time: float = 1000.0):
    return {
        "code": code,
        "name": f"Stock_{code}",
        "resample": resample,
        "added_time": added_time,
        "created_time": added_time,
        "trade_date": datetime.datetime.now().strftime("%Y-%m-%d"),
        "below_nclose_count": 0,
        "below_nclose_start": 0.0,
        "below_last_close_count": 0,
        "below_last_close_start": 0.0,
        "last_alert": 0.0,
        "rules": [{"id": "r1"}],
        "rule_keys": {"r1"},
        "snapshot": {
            "rules_triggered": {"r1": True},
            "sector_stats": ["tech"],
            "day_df": pd.DataFrame({"close": [10.0]}),
            "klines": [{"close": 10.0}],
        },
    }


# ---------------------------------------------------------------------------
# 1. Batch 2: Slot Lifecycle & Counter Isolation
# ---------------------------------------------------------------------------

def test_batch2_done_before_commit_blocks_reentry_and_preserves_sequential_increments(monkeypatch):
    import stock_live_strategy as sls_mod

    monkeypatch.setattr(sls_mod, "StockSelector", None)
    s = _make_strategy_harness()
    try:
        key = "600000_d"
        s._monitored_stocks[key] = _make_monitored_entry("600000", "d")
        df = _make_sample_df(("600000",))

        # Verify _make_isolated_stock_input isolates mutable containers & counters
        # while keeping heavy read-only refs intact.
        worker_data, worker_snap = s._make_isolated_stock_input(s._monitored_stocks[key])
        worker_data["below_nclose_count"] = 99
        worker_snap["rules_triggered"]["r2"] = True
        worker_snap["sector_stats"].append("ai")
        worker_data["rules"].append({"id": "r2"})
        worker_data["rule_keys"].add("r2")
        assert s._monitored_stocks[key]["below_nclose_count"] == 0
        assert "r2" not in s._monitored_stocks[key]["snapshot"]["rules_triggered"]
        assert s._monitored_stocks[key]["snapshot"]["sector_stats"] == ["tech"]
        assert len(s._monitored_stocks[key]["rules"]) == 1
        assert s._monitored_stocks[key]["rule_keys"] == {"r1"}
        assert worker_snap["day_df"] is s._monitored_stocks[key]["snapshot"]["day_df"]
        assert worker_snap["klines"] is s._monitored_stocks[key]["snapshot"]["klines"]

        # Simulate Future already done (Future.done() == True) BEFORE commit runs
        done_fut = Future()
        done_fut.set_result(
            {
                "key": key,
                "code": "600000",
                "snapshot_updates": {"round": 1},
                "data_counter_updates": {"below_nclose_count": 1},
            }
        )
        assert done_fut.done() is True

        token1 = "600000_tok1"
        with s._lock:
            s._inflight_code_slots["600000"] = (token1, done_fut, key)
            s._inflight_slot_meta[token1] = (
                1000.0,
                1000.0,
                datetime.datetime.now().strftime("%Y-%m-%d"),
                datetime.datetime.now().strftime("%Y-%m-%d"),
            )

        submit_calls = []
        monkeypatch.setattr(s, "executor", SimpleNamespace(submit=lambda *a, **kw: submit_calls.append(a)))

        # Concurrent check while Future.done() is True but commit hasn't released slot:
        # Must see slot occupied, skip submission, record manual scan, and NOT read stale counter=0.
        s._check_strategies(df, [key], resample="d", manual_scan=True)
        assert submit_calls == []
        assert "600000" in s._pending_manual_codes
        assert s._monitored_stocks[key]["below_nclose_count"] == 0

        # Now commit Round 1 and verify idempotency
        assert s._commit_and_release_single_stock_result("600000", key, token1, done_fut) is True
        assert s._commit_and_release_single_stock_result("600000", key, token1, done_fut) is False
        assert "600000" not in s._inflight_code_slots
        assert s._monitored_stocks[key]["below_nclose_count"] == 1
        assert s._monitored_stocks[key]["snapshot"]["round"] == 1

        # Round 2 runs through real executor: reads count=1 -> increments to 2 (+2 total, never +1)
        s.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="TestLeaf2")

        def worker_inc(k, row_d, wdata, *_args):
            nxt = wdata["below_nclose_count"] + 1
            return {
                "key": k,
                "code": "600000",
                "snapshot_updates": {"round": 2},
                "data_counter_updates": {"below_nclose_count": nxt},
            }

        monkeypatch.setattr(s, "_detect_signals_single_stock", worker_inc)
        s._check_strategies(df, [key], resample="d", manual_scan=True)
        assert s._monitored_stocks[key]["below_nclose_count"] == 2
        assert s._monitored_stocks[key]["snapshot"]["round"] == 2
        assert "600000" not in s._inflight_code_slots
        assert "600000" not in s._pending_manual_codes

        # Stale added_time check: commit discards result if stock entry was replaced mid-flight
        stale_fut = Future()
        stale_fut.set_result(
            {
                "key": key,
                "code": "600000",
                "snapshot_updates": {"round": 999},
                "data_counter_updates": {"below_nclose_count": 999},
            }
        )
        token_stale = "600000_tok_stale"
        with s._lock:
            s._inflight_code_slots["600000"] = (token_stale, stale_fut, key)
            s._inflight_slot_meta[token_stale] = (
                1000.0,
                1000.0,
                datetime.datetime.now().strftime("%Y-%m-%d"),
                datetime.datetime.now().strftime("%Y-%m-%d"),
            )
            s._monitored_stocks[key]["added_time"] = 2000.0

        assert s._commit_and_release_single_stock_result("600000", key, token_stale, stale_fut) is False
        assert "600000" not in s._inflight_code_slots
        assert s._monitored_stocks[key]["below_nclose_count"] == 2
    finally:
        s.executor.shutdown(wait=True)
        s._coord_executor.shutdown(wait=True)


def test_batch2_timeout_late_callback_commits_and_releases_slot(monkeypatch):
    import concurrent.futures
    import stock_live_strategy as sls_mod

    monkeypatch.setattr(sls_mod, "StockSelector", None)
    s = _make_strategy_harness()
    try:
        key = "600000_d"
        s._monitored_stocks[key] = _make_monitored_entry("600000", "d")
        df = _make_sample_df(("600000",))

        started = threading.Event()
        release_worker = threading.Event()
        committed_done = threading.Event()

        def slow_worker(k, row_d, wdata, *_args):
            started.set()
            assert release_worker.wait(timeout=5.0)
            return {
                "key": k,
                "code": "600000",
                "snapshot_updates": {"late_committed": True},
                "data_counter_updates": {"below_nclose_count": 5, "below_last_close_count": 3},
                "last_alert": 12345.0,
                "signal_item": {"code": "600000", "tag": "late_sig"},
                "status_item": {"code": "600000", "tag": "late_status"},
            }

        monkeypatch.setattr(s, "_detect_signals_single_stock", slow_worker)

        orig_commit = s._commit_and_release_single_stock_result

        def wrapped_commit(*args, **kwargs):
            res = orig_commit(*args, **kwargs)
            if kwargs.get("is_late_callback"):
                committed_done.set()
            return res

        monkeypatch.setattr(s, "_commit_and_release_single_stock_result", wrapped_commit)

        def timeout_as_completed(fs, timeout=None):
            assert timeout == 25
            assert started.wait(timeout=3.0)
            raise concurrent.futures.TimeoutError("simulated 25s batch timeout")
            yield  # pragma: no cover

        monkeypatch.setattr(concurrent.futures, "as_completed", timeout_as_completed)

        # Run coordinator check -> hits TimeoutError while worker is still blocked
        s._check_strategies(df, [key], resample="d")

        # Slot must STILL be held while slow worker is running (not dropped or canceled)
        with s._lock:
            assert "600000" in s._inflight_code_slots
            _tok, fut, _k = s._inflight_code_slots["600000"]
            assert not fut.cancelled()
            assert not fut.done()

        # Unblock worker -> late callback must commit snapshot, counters, db_queue, and release slot
        release_worker.set()
        assert committed_done.wait(timeout=5.0)
        # Wait briefly for callback to finish slot pop if needed
        fut.result(timeout=2.0)
        deadline = time.monotonic() + 2.0
        while "600000" in s._inflight_code_slots and time.monotonic() < deadline:
            time.sleep(0.01)

        with s._lock:
            assert "600000" not in s._inflight_code_slots
            entry = s._monitored_stocks[key]
            assert entry["snapshot"]["late_committed"] is True
            assert entry["below_nclose_count"] == 5
            assert entry["below_last_close_count"] == 3
            assert entry["last_alert"] == 12345.0

        queued = []
        while not s.db_queue.empty():
            queued.append(s.db_queue.get_nowait())
        queued_fns = [item[0] for item in queued]
        assert s.trading_logger.log_signal_batch in queued_fns
        assert s.trading_logger.log_status_batch in queued_fns
    finally:
        s.executor.shutdown(wait=True)
        s._coord_executor.shutdown(wait=True)


def test_batch2_same_code_across_resamples_shares_code_slot_and_process_data_uses_coord_executor(monkeypatch):
    import stock_live_strategy as sls_mod

    monkeypatch.setattr(sls_mod, "StockSelector", None)
    s = _make_strategy_harness()
    try:
        s._monitored_stocks["600000_d"] = _make_monitored_entry("600000", "d")
        s._monitored_stocks["600000_60"] = _make_monitored_entry("600000", "60")
        df = _make_sample_df(("600000",))

        d_entered = threading.Event()
        d_release = threading.Event()
        active_for_code = {"count": 0, "max_concurrent": 0}
        counter_lock = threading.Lock()
        executed_keys = []

        def tracked_worker(k, row_d, wdata, *_args):
            with counter_lock:
                active_for_code["count"] += 1
                active_for_code["max_concurrent"] = max(
                    active_for_code["max_concurrent"], active_for_code["count"]
                )
                executed_keys.append(k)
            try:
                if k == "600000_d":
                    d_entered.set()
                    assert d_release.wait(timeout=5.0)
                return {
                    "key": k,
                    "code": "600000",
                    "snapshot_updates": {"ran": k},
                    "data_counter_updates": {"below_nclose_count": wdata["below_nclose_count"] + 1},
                }
            finally:
                with counter_lock:
                    active_for_code["count"] -= 1

        monkeypatch.setattr(s, "_detect_signals_single_stock", tracked_worker)

        t_daily = threading.Thread(target=s._check_strategies, args=(df, ["600000_d"]), kwargs={"resample": "d"})
        t_daily.start()
        assert d_entered.wait(timeout=3.0)

        # While 600000_d is in-flight, 600000_60 must see '600000' occupied and skip!
        s._check_strategies(df, ["600000_60"], resample="60")
        assert executed_keys == ["600000_d"]
        assert active_for_code["max_concurrent"] == 1

        d_release.set()
        t_daily.join(timeout=5.0)
        assert not t_daily.is_alive()
        assert "600000" not in s._inflight_code_slots

        # Once 600000_d commits & releases slot, 600000_60 can proceed cleanly
        s._check_strategies(df, ["600000_60"], resample="60")
        assert executed_keys == ["600000_d", "600000_60"]
        assert active_for_code["max_concurrent"] == 1
        assert s._monitored_stocks["600000_d"]["snapshot"]["ran"] == "600000_d"
        assert s._monitored_stocks["600000_60"]["snapshot"]["ran"] == "600000_60"

        # Verify process_data routes _check_strategies to _coord_executor (not self.executor)
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        monkeypatch.setattr(sls_mod.cct, "get_trade_date_status", lambda: False)
        monkeypatch.setattr(sls_mod.cct, "get_work_time_duration", lambda: False)
        coord_mock = Mock()
        leaf_mock = Mock()
        s.enabled = True
        s._df_lock = threading.RLock()
        s.master = None
        s.scan_hot_concepts_status = False
        s._rank_scan_done_today = True
        s._last_rank_scan_date = today_str
        s._last_settlement_date = today_str
        s.auto_loop_enabled = True
        s._daily_settled = True
        s._last_process_time = 0.0
        s._coord_executor = coord_mock
        s.executor = leaf_mock
        s.process_data(df, resample="d", manual_scan=True)
        coord_mock.submit.assert_called_once()
        assert coord_mock.submit.call_args.args[0] == s._check_strategies
        leaf_mock.submit.assert_not_called()
    finally:
        s.executor.shutdown(wait=True)
        s._coord_executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 2. Batch 1b: HDF Prune Check State Machine
# ---------------------------------------------------------------------------

def _make_mi_batch(ticktime: str, n_codes: int = 30, extra_col: bool = False) -> pd.DataFrame:
    codes = [f"{600000 + i:06d}" for i in range(n_codes)]
    idx = pd.MultiIndex.from_product([codes, [ticktime]], names=["code", "ticktime"])
    data = {
        "close": [10.0 + (i % 5) * 0.1 for i in range(n_codes)],
        "high": [10.5 for _ in range(n_codes)],
        "low": [9.5 for _ in range(n_codes)],
        "llastp": [10.0 for _ in range(n_codes)],
        "volume": [1000.0 for _ in range(n_codes)],
    }
    if extra_col:
        data["extra_col"] = [1.0 for _ in range(n_codes)]
    return pd.DataFrame(data, index=idx)


def test_batch1b_hdf_prune_state_machine_budgets_invalidation_and_resets(tmp_path, monkeypatch):
    target = tmp_path / "prune_state_test.h5"
    norm_target = h5a.os.path.normcase(h5a.os.path.abspath(str(target)))
    table = "tick_d"
    sibling_table = "tick_sib"

    real_get = h5a.cct.get_ramdisk_path
    monkeypatch.setattr(
        h5a.cct,
        "get_ramdisk_path",
        lambda name: str(tmp_path / h5a.os.path.basename(str(name)))
        if "prune_state_test" in str(name)
        else real_get(name),
    )
    monkeypatch.setattr(h5a, "RAMDISK_KEY", 0)

    # Seed file with two tables so physical size > sizelimit * 1.1 (with sizelimit=0.001 MB)
    # and per-code row count is 1 (<= min_rows * trigger_ratio = 60, so no logical prune cut).
    seed_df = _make_mi_batch("2026-11-16 09:30:00", n_codes=30)
    with pd.HDFStore(target, mode="w") as store:
        store.put(table, seed_df, format="table")
        store.put(sibling_table, seed_df, format="table")

    read_hdf_calls = []
    real_read_hdf = h5a.pd.read_hdf

    def spy_read_hdf(path, key=None, **kwargs):
        read_hdf_calls.append((str(path), key))
        return real_read_hdf(path, key=key, **kwargs)

    monkeypatch.setattr(h5a.pd, "read_hdf", spy_read_hdf)

    fake_clock = {"t": 1000.0}
    monkeypatch.setattr(h5a.time, "monotonic", lambda: fake_clock["t"])

    h5a._HDF_PRUNE_CHECK_STATE.pop(norm_target, None)
    try:
        sizelimit = 0.001

        # 1) Initial write: no state -> must run read_hdf, verify no cut, store state
        df1 = _make_mi_batch("2026-11-16 09:31:00")
        assert h5a.write_hdf_db(str(target), df1, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert len(read_hdf_calls) == 1
        st = h5a._HDF_PRUNE_CHECK_STATE[norm_target][table]
        assert st["writes_since_check"] == 0
        assert st["rows_added_since_check"] == 0
        assert st["expected_version"] == h5a._file_stat_version(str(target))

        # Seed sibling table state at the same expected_version to test sibling sync
        h5a._HDF_PRUNE_CHECK_STATE[norm_target][sibling_table] = {
            "expected_version": st["expected_version"],
            "checked_size_mb": st["checked_size_mb"],
            "checked_sizelimit": sizelimit,
            "writes_since_check": 0,
            "rows_added_since_check": 0,
            "checked_at_monotonic": fake_clock["t"],
        }

        # 2) Next 10 normal appends: skip redundant read_hdf and advance expected_version + counters
        for idx in range(10):
            fake_clock["t"] += 1.0
            df_n = _make_mi_batch(f"2026-11-16 09:{32 + idx:02d}:00")
            assert h5a.write_hdf_db(str(target), df_n, table=table, MultiIndex=True, sizelimit=sizelimit) is True
            cur_ver = h5a._file_stat_version(str(target))
            st = h5a._HDF_PRUNE_CHECK_STATE[norm_target][table]
            assert st["writes_since_check"] == idx + 1
            assert st["rows_added_since_check"] == (idx + 1) * len(df_n)
            assert st["expected_version"] == cur_ver
            # Sibling table expected_version also synced so own write doesn't invalidate it
            assert h5a._HDF_PRUNE_CHECK_STATE[norm_target][sibling_table]["expected_version"] == cur_ver

        assert len(read_hdf_calls) == 1  # All 10 writes skipped read_hdf!

        # 3) Budget 1: 11th write (writes_since_check == 10) forces recheck and resets counters
        df_11 = _make_mi_batch("2026-11-16 09:42:00")
        assert h5a.write_hdf_db(str(target), df_11, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert len(read_hdf_calls) == 2
        assert h5a._HDF_PRUNE_CHECK_STATE[norm_target][table]["writes_since_check"] == 0

        # 4) Budget 2: rows_added_since_check + len(df) >= 30000 forces recheck
        h5a._HDF_PRUNE_CHECK_STATE[norm_target][table]["rows_added_since_check"] = 29980
        df_rows = _make_mi_batch("2026-11-16 09:43:00", n_codes=30)
        assert h5a.write_hdf_db(str(target), df_rows, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert len(read_hdf_calls) == 3

        # 5) Budget 3: >= 300s elapsed forces recheck
        fake_clock["t"] += 300.0
        df_ttl = _make_mi_batch("2026-11-16 09:44:00")
        assert h5a.write_hdf_db(str(target), df_ttl, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert len(read_hdf_calls) == 4

        # 6) Budget 4: physical size > checked_size_mb * 1.10 forces recheck
        h5a._HDF_PRUNE_CHECK_STATE[norm_target][table]["checked_size_mb"] *= 0.5
        df_size = _make_mi_batch("2026-11-16 09:45:00")
        assert h5a.write_hdf_db(str(target), df_size, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert len(read_hdf_calls) == 5

        # 7) External file modification (mtime_ns/size mismatch) invalidates immediately
        cur_mtime_ns = target.stat().st_mtime_ns
        h5a.os.utime(target, ns=(cur_mtime_ns, cur_mtime_ns + 5_000_000_000))
        df_ext = _make_mi_batch("2026-11-16 09:46:00")
        assert h5a.write_hdf_db(str(target), df_ext, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert len(read_hdf_calls) == 6
        assert sibling_table not in h5a._HDF_PRUNE_CHECK_STATE[norm_target]

        # 8) Reset on rewrite=True
        assert table in h5a._HDF_PRUNE_CHECK_STATE[norm_target]
        df_rw = _make_mi_batch("2026-11-16 09:47:00")
        assert h5a.write_hdf_db(str(target), df_rw, table=table, MultiIndex=True, rewrite=True, sizelimit=sizelimit) is True
        assert table not in h5a._HDF_PRUNE_CHECK_STATE.get(norm_target, {})

        # Re-establish state cleanly before testing schema rebuild reset
        df_seed_again = _make_mi_batch("2026-11-16 09:48:00")
        assert h5a.write_hdf_db(str(target), df_seed_again, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert table in h5a._HDF_PRUNE_CHECK_STATE[norm_target]

        # 9) Reset on schema rebuild
        orig_put = h5a.put_table_safe
        put_calls = {"n": 0}

        def flaky_schema_put(store, tbl, frame, **kw):
            put_calls["n"] += 1
            if put_calls["n"] == 1:
                raise ValueError("cannot match existing table structure")
            return orig_put(store, tbl, frame, **kw)

        monkeypatch.setattr(h5a, "put_table_safe", flaky_schema_put)
        df_schema = _make_mi_batch("2026-11-16 09:49:00")
        assert h5a.write_hdf_db(str(target), df_schema, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert table not in h5a._HDF_PRUNE_CHECK_STATE.get(norm_target, {})
        monkeypatch.setattr(h5a, "put_table_safe", orig_put)

        # Re-establish state cleanly before testing failed replace reset
        df_seed_fail = _make_mi_batch("2026-11-16 09:50:00")
        assert h5a.write_hdf_db(str(target), df_seed_fail, table=table, MultiIndex=True, sizelimit=sizelimit) is True
        assert norm_target in h5a._HDF_PRUNE_CHECK_STATE

        # 10) Reset on failed os.replace
        monkeypatch.setattr(h5a.os, "replace", Mock(side_effect=OSError("disk locked")))
        monkeypatch.setattr(h5a.time, "sleep", lambda _s: None)
        df_fail = _make_mi_batch("2026-11-16 09:51:00")
        assert h5a.write_hdf_db(str(target), df_fail, table=table, MultiIndex=True, sizelimit=sizelimit) is False
        assert norm_target not in h5a._HDF_PRUNE_CHECK_STATE
    finally:
        h5a._HDF_PRUNE_CHECK_STATE.pop(norm_target, None)
        for p in tmp_path.glob("prune_state_test.h5.tmp*"):
            try:
                p.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 3. Batch 1a: send_df Alias Preservation, Rollover Digest Reuse & Shared Baseline
# ---------------------------------------------------------------------------

def _run_send_df_once(resample: str, same_bus_object: bool, trade_day_rollover: bool = False):
    from tk_frame_fingerprint import (
        content_requires_send,
        has_sync_consumer,
        is_new_trade_snapshot,
        needs_full_for_null_or_rows,
        recover_blocked_sync_ports,
        send_content_fingerprint,
    )

    df_daily = pd.DataFrame({"trade": [10.0, 20.0]}, index=["000001", "000002"])
    df_res = df_daily if same_bus_object else pd.DataFrame({"trade": [11.0, 21.0]}, index=["000001", "000002"])

    twap_calls = []

    class FakeKlineCache:
        def attach_multiday_twap_to_df(self, frame):
            twap_calls.append(frame)

    fp_calls = []

    def spy_send_fp(frame):
        fp_calls.append(frame)
        return send_content_fingerprint(frame)

    import sys
    import types

    fake_rds = types.ModuleType("realtime_data_service")
    fake_rds.get_global_kline_cache = lambda: FakeKlineCache()
    orig_rds = sys.modules.get("realtime_data_service")
    sys.modules["realtime_data_service"] = fake_rds

    try:
        owner = SimpleNamespace(
            _send_sync_lock=threading.Lock(),
            _df_sync_running=True,
            _vis_enabled_cache=True,
            _temp_dynamic_ports=set(),
            _send_df_wake_event=threading.Event(),
            _send_linkage_quotes_to_ats=lambda: None,
            _last_send_trade_date="2026-11-15" if trade_day_rollover else "2026-11-16",
            _last_vis_bus_version=0,
            _last_sent_source_version=0,
            _last_send_source_fingerprint=b"old-fp",
            _df_first_send_done=True,
            _ipc_sync_state_lock=threading.Lock(),
            _force_full_sync_pending=False,
            _last_forced_sync_time=0.0,
            df_all=df_daily,
            df_all_res=df_res,
            global_values=SimpleNamespace(getkey=lambda _k: resample),
            market_bus=SimpleNamespace(
                get_latest_dual=lambda since_version=0: (42, df_daily, df_daily, time.time(), df_res, df_res)
            ),
            _record_latency_sample=lambda *a, **kw: None,
            sync_version=0,
            sync_version_daily=0,
            racing_detector=None,
            viz_conn=None,
            qt_process=None,
            _viz_ipc_cooldown_until=0.0,
        )

        # Stop loop immediately when viz_conn send or sleep/cooldown completes one cycle
        class StopLoop:
            def __init__(self, target_owner):
                self.owner = target_owner

            def is_alive(self):
                return True

        class FakeConn:
            def __init__(self, target_owner):
                self.owner = target_owner
                self.sent = []

            def send(self, payload):
                self.sent.append(payload)
                self.owner._df_sync_running = False

        conn = FakeConn(owner)
        owner.viz_conn = (conn, None)
        owner.qt_process = StopLoop(owner)

        import contextlib
        import pickle
        import struct
        import uuid

        @contextlib.contextmanager
        def noop_ctx(*_a, **_kw):
            yield

        send_df_fn = _extract_method(
            "instock_MonitorTK.py",
            "StockMonitorApp",
            "send_df",
            cct=SimpleNamespace(
                get_work_time=lambda: True,
                get_today=lambda: "2026-11-16",
                get_trade_date_status=lambda: True,
                duration_sleep_time=0.0,
                print_timing_summary_filter=lambda *a, **kw: None,
            ),
            datetime=datetime.datetime,
            uuid=uuid,
            pickle=pickle,
            struct=struct,
            timed_ctx=noop_ctx,
            has_sync_consumer=has_sync_consumer,
            recover_blocked_sync_ports=recover_blocked_sync_ports,
            is_new_trade_snapshot=is_new_trade_snapshot,
            send_content_fingerprint=spy_send_fp,
            needs_full_for_null_or_rows=needs_full_for_null_or_rows,
            content_requires_send=content_requires_send,
        )
        send_df_fn(owner)
        return owner, df_daily, df_res, twap_calls, fp_calls, conn.sent
    finally:
        if orig_rds is None:
            sys.modules.pop("realtime_data_service", None)
        else:
            sys.modules["realtime_data_service"] = orig_rds


def test_batch1a_send_df_alias_preservation_shared_baseline_and_rollover_digest_reuse():
    # Case 1: cur_resample == 'd' with distinct bus object -> df_bus_all_res aliased to df_bus_all,
    # TWAP attached once, and df_daily_prev is df_ui_prev (shared read-only baseline).
    owner_d, orig_daily, orig_res, twap_d, fp_d, sent_d = _run_send_df_once(
        resample="d", same_bus_object=False, trade_day_rollover=True
    )
    assert len(sent_d) == 1
    assert len(twap_d) == 1
    assert twap_d[0] is not orig_daily
    assert owner_d.df_daily_prev is owner_d.df_ui_prev
    # Rollover preview computed fingerprint once on preview_df and reused it for source_fp
    assert sum(1 for f in fp_d if f is orig_daily) == 1

    # Case 2: cur_resample == '60' when bus returns df_bus_all_res is df_bus_all (same_bus_track=True)
    # Must preserve alias to copied df_bus_all and attach TWAP only once (not twice).
    owner_same, orig_daily_2, _, twap_same, _, sent_same = _run_send_df_once(
        resample="60", same_bus_object=True, trade_day_rollover=False
    )
    assert len(sent_same) == 1
    assert len(twap_same) == 1
    assert twap_same[0] is not orig_daily_2
    assert owner_same.df_daily_prev is not owner_same.df_ui_prev

    # Case 3: cur_resample == '60' with distinct df_bus_all_res -> both copied & TWAP attached independently,
    # and df_daily_prev is NOT df_ui_prev.
    owner_60, orig_daily_3, orig_res_3, twap_60, _, sent_60 = _run_send_df_once(
        resample="60", same_bus_object=False, trade_day_rollover=False
    )
    assert len(sent_60) == 1
    assert len(twap_60) == 2
    assert twap_60[0] is not orig_daily_3 and twap_60[1] is not orig_res_3
    assert owner_60.df_daily_prev is not owner_60.df_ui_prev


# ---------------------------------------------------------------------------
# 4. Batch 1c: _scan_external_windows Per-Handle Liveness & Negative Cache TTL
# ---------------------------------------------------------------------------

def test_batch1c_scan_external_windows_liveness_reuse_negative_ttl_and_force(monkeypatch):
    fake_clock = {"t": 100.0}
    enum_calls = []

    windows_state = {
        101: ("TradeVisualizer", True, True),
        202: ("股票异动数据监控", False, False),  # missing / closed initially
    }

    class FakeUser32:
        def IsWindow(self, hwnd):
            return hwnd in windows_state and windows_state[hwnd][1]

        def IsWindowVisible(self, hwnd):
            return hwnd in windows_state and windows_state[hwnd][2]

        def IsHungAppWindow(self, _hwnd):
            return False

        def GetWindowTextW(self, hwnd, buf, _size):
            if hwnd not in windows_state:
                return 0
            title = windows_state[hwnd][0]
            buf.value = title
            return len(title)

        def EnumWindows(self, callback, lparam):
            enum_calls.append(fake_clock["t"])
            for hwnd in list(windows_state):
                if not callback(hwnd, lparam):
                    break
            return True

    fake_user32 = FakeUser32()
    monkeypatch.setattr(ctypes.windll, "user32", fake_user32)
    monkeypatch.setattr(time, "time", lambda: fake_clock["t"])

    scan = _extract_method(
        "instock_MonitorTK.py",
        "StockMonitorApp",
        "_scan_external_windows",
    )
    owner = SimpleNamespace()

    # 1) Cold scan populates visualizer=101, stock_monitor=0, sets _win_negative_until = 130.0
    res1 = scan(owner, force=False)
    assert res1["visualizer"] == 101
    assert res1["stock_monitor"] == 0
    assert owner._win_negative_until == 130.0
    assert len(enum_calls) == 1

    # 2) After 10s (> 3s short TTL, < 30s negative TTL), visualizer=101 is still valid & visible:
    # must reuse cache WITHOUT calling EnumWindows even though stock_monitor == 0!
    fake_clock["t"] = 110.0
    res2 = scan(owner, force=False)
    assert res2["visualizer"] == 101
    assert len(enum_calls) == 1

    # 3) force=True overrides both negative TTL and active reuse and rescans immediately
    windows_state[202] = ("股票异动数据监控", True, True)
    fake_clock["t"] = 112.0
    res3 = scan(owner, force=True)
    assert res3["stock_monitor"] == 202
    assert owner._win_negative_until == 142.0
    assert len(enum_calls) == 2

    # 4) Close stock_monitor handle (202): after >3s, per-handle check detects dead hwnd,
    # clears it to 0, and triggers EnumWindows rescan.
    windows_state[202] = ("股票异动数据监控", False, False)
    fake_clock["t"] = 120.0
    res4 = scan(owner, force=False)
    assert res4["visualizer"] == 101
    assert res4["stock_monitor"] == 0
    assert owner._win_negative_until == 150.0
    assert len(enum_calls) == 3

    # 5) Within new negative TTL (145.0 < 150.0), reuse without EnumWindows;
    # once negative TTL expires (151.0 >= 150.0), trigger EnumWindows again.
    fake_clock["t"] = 145.0
    scan(owner, force=False)
    assert len(enum_calls) == 3

    fake_clock["t"] = 151.0
    scan(owner, force=False)
    assert len(enum_calls) == 4


# ---------------------------------------------------------------------------
# 5. Batch 2 Lifecycle Edge Cases (Tests 7-9 from Codex Review)
# ---------------------------------------------------------------------------

def test_batch2_same_hour_delete_and_readd_monitor_rejects_stale_worker_result(monkeypatch):
    import stock_live_strategy as sls_mod

    monkeypatch.setattr(sls_mod, "StockSelector", None)
    s = _make_strategy_harness()
    s.signal_history = deque(maxlen=200)
    s._save_monitors = lambda: None
    s._pending_manual_code_contexts = {}
    s._last_concept_top5_by_resample = {}
    s.trading_logger = Mock()
    s.trading_logger.get_trades.return_value = []
    s.trading_logger.get_batch_consecutive_losses.return_value = {}
    try:
        # Use real add_monitor entry point (hour-granularity created_time, no added_time)
        assert s.add_monitor("600000", "Stock_600000", "price_gt", 10.0, resample="d") == "added"
        first_entry = s._monitored_stocks["600000"]
        assert "added_time" not in first_entry
        first_created = first_entry["created_time"]
        first_gen = first_entry["_monitor_gen"]

        df = _make_sample_df(("600000",))
        started = threading.Event()
        release_worker = threading.Event()

        def slow_worker(k, row_d, wdata, *_args):
            started.set()
            assert release_worker.wait(timeout=5.0)
            return {
                "key": k,
                "code": "600000",
                "snapshot_updates": {"stale_overwrite": True},
                "data_counter_updates": {"below_nclose_count": 99},
            }

        monkeypatch.setattr(s, "_detect_signals_single_stock", slow_worker)

        commit_results = []
        orig_commit = s._commit_and_release_single_stock_result

        def spy_commit(*args, **kwargs):
            res = orig_commit(*args, **kwargs)
            commit_results.append(res)
            return res

        monkeypatch.setattr(s, "_commit_and_release_single_stock_result", spy_commit)

        t = threading.Thread(target=s._check_strategies, args=(df, ["600000"]), kwargs={"resample": "d"})
        t.start()
        assert started.wait(timeout=3.0)

        with s._lock:
            old_token, old_fut, old_key = s._inflight_code_slots["600000"]

        # Delete and re-add the same stock within the same hour
        assert s.remove_monitor("600000") is True
        assert s.add_monitor("600000", "Stock_600000", "price_gt", 10.0, resample="d") == "added"
        new_entry = s._monitored_stocks["600000"]
        assert new_entry is not first_entry
        assert new_entry["created_time"] == first_created
        assert "added_time" not in new_entry
        assert new_entry["_monitor_gen"] > first_gen
        new_entry["below_nclose_count"] = 0
        new_entry["snapshot"] = {"fresh": True}

        # Let old worker finish -> coordinator commit must reject stale result
        release_worker.set()
        t.join(timeout=5.0)
        assert not t.is_alive()

        assert commit_results == [False]
        # Direct invocation with old token also returns False without touching new entry
        assert s._commit_and_release_single_stock_result("600000", old_key, old_token, old_fut) is False
        assert s._monitored_stocks["600000"] is new_entry
        assert s._monitored_stocks["600000"]["below_nclose_count"] == 0
        assert s._monitored_stocks["600000"]["snapshot"] == {"fresh": True}
    finally:
        s.executor.shutdown(wait=True)
        s._coord_executor.shutdown(wait=True)


def test_batch2_pending_manual_code_triggers_followup_scan_on_slot_release(monkeypatch):
    import stock_live_strategy as sls_mod

    monkeypatch.setattr(sls_mod, "StockSelector", None)
    s = _make_strategy_harness()
    s._pending_manual_code_contexts = {}
    s._last_concept_top5_by_resample = {"d": ["AI"]}
    s._is_stopping = False
    s.max_fetch_kline = 1  # Strict RR truncation: 3-stock pool, max_fetch=1
    try:
        keys = ["600000_d", "600001_d", "600002_d"]
        for idx, k in enumerate(keys, start=1):
            c = k.split("_")[0]
            ent = _make_monitored_entry(c, "d")
            ent["_monitor_gen"] = idx
            s._monitored_stocks[k] = ent

        key = "600000_d"
        entry = s._monitored_stocks[key]
        df = _make_sample_df(("600000", "600001", "600002"))
        df.index = pd.Index(df.index.astype(str), dtype="object")

        inflight_fut = Future()
        token = "600000_busy_tok"
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        with s._lock:
            s._inflight_code_slots["600000"] = (token, inflight_fut, key)
            s._inflight_slot_meta[token] = (
                entry,
                entry["_monitor_gen"],
                entry["added_time"],
                entry["created_time"],
                entry["trade_date"],
                today_str,
            )

        # Force RR pool & cursor to point to 600001_d (index 1)
        sls_mod.StockLiveStrategy._kline_rr_pools_static = {"d": list(keys)}
        sls_mod.StockLiveStrategy._kline_rr_cursors_static = {"d": 1}

        # Manual scan arrives for 600000_d while its slot is occupied -> records pending code & context
        s._check_strategies(df, [key], resample="d", manual_scan=True)
        assert "600000" in s._pending_manual_codes
        assert "600000" in s._pending_manual_code_contexts
        ctx_df, ctx_top5, ctx_resample = s._pending_manual_code_contexts["600000"]
        assert ctx_df is df
        assert ctx_top5 == ["AI"]
        assert ctx_resample == "d"

        # Reset RR cursor back to index 1 (600001_d) before follow-up scan runs
        sls_mod.StockLiveStrategy._kline_rr_pools_static["d"] = list(keys)
        sls_mod.StockLiveStrategy._kline_rr_cursors_static["d"] = 1

        executed_followup_keys = []
        monkeypatch.setattr(
            s,
            "_detect_signals_single_stock",
            lambda k, row_d, wdata, *_a: (
                executed_followup_keys.append(k)
                or {
                    "key": k,
                    "code": str(k).split("_")[0],
                    "snapshot_updates": {"rescanned": True},
                    "data_counter_updates": {"below_nclose_count": 2},
                }
            ),
        )

        followup_calls = []

        def real_followup_process_data(frame, concept_top5=None, resample="d", manual_scan=False):
            followup_calls.append((frame, concept_top5, resample, manual_scan))
            # Pass full pool keys just like real process_data(:1579), with max_fetch=1 and cursor at 600001_d
            s._check_strategies(frame, list(s._monitored_stocks.keys()), resample=resample, manual_scan=manual_scan)

        monkeypatch.setattr(s, "process_data", real_followup_process_data)

        # Late task completes and commits -> releases slot, keeps pending until _check_strategies prioritizes & submits 600000_d
        inflight_fut.set_result(
            {
                "key": key,
                "code": "600000",
                "snapshot_updates": {"round": 1},
                "data_counter_updates": {"below_nclose_count": 1},
            }
        )
        assert s._commit_and_release_single_stock_result(
            "600000", key, token, inflight_fut, is_late_callback=True
        ) is True
        assert len(followup_calls) == 1
        assert followup_calls[0][0] is df
        assert followup_calls[0][1] == ["AI"]
        assert followup_calls[0][2] == "d"
        assert followup_calls[0][3] is True
        # Target 600000_d MUST be prioritized and executed despite max_fetch=1 and RR cursor=1 (600001_d)
        assert executed_followup_keys == ["600000_d"]
        assert s._monitored_stocks["600000_d"]["snapshot"].get("rescanned") is True
        assert s._monitored_stocks["600000_d"]["below_nclose_count"] == 2
        assert "600000" not in s._inflight_code_slots
        assert "600000" not in s._pending_manual_codes
        assert "600000" not in s._pending_manual_code_contexts
    finally:
        s.executor.shutdown(wait=True)
        s._coord_executor.shutdown(wait=True)


def test_batch2_late_result_after_stop_is_rejected_and_does_not_enqueue_db():
    s = _make_strategy_harness()
    s._pending_manual_code_contexts = {}
    s._pending_manual_scans = {}
    s._is_stopping = False
    try:
        key = "600000_d"
        entry = _make_monitored_entry("600000", "d")
        entry["_monitor_gen"] = 1
        s._monitored_stocks[key] = entry
        df = _make_sample_df(("600000",))

        # Part 1: Interleaved race where callback pauses while resolving trading_logger.log_signal_batch,
        # stop() runs to completion, and callback resumes -> must NOT enqueue to db_queue and must return False.
        race_fut = Future()
        race_fut.set_result(
            {
                "key": key,
                "code": "600000",
                "snapshot_updates": {"interleaved_stop": True},
                "data_counter_updates": {"below_nclose_count": 55},
                "signal_item": {"code": "600000", "tag": "interleaved_stop"},
            }
        )
        race_token = "600000_race_tok"
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        with s._lock:
            s._inflight_code_slots["600000"] = (race_token, race_fut, key)
            s._inflight_slot_meta[race_token] = (
                entry,
                1,
                entry["added_time"],
                entry["created_time"],
                entry["trade_date"],
                today_str,
            )

        in_logger_getter = threading.Event()
        allow_logger_continue = threading.Event()

        class PausingLogger:
            @property
            def log_signal_batch(self):
                in_logger_getter.set()
                assert allow_logger_continue.wait(timeout=5.0)
                return lambda *_a, **_kw: None

        s.trading_logger = PausingLogger()
        race_outcomes = []

        def run_late_commit():
            race_outcomes.append(
                s._commit_and_release_single_stock_result(
                    "600000", key, race_token, race_fut, is_late_callback=True
                )
            )

        cb_thread = threading.Thread(target=run_late_commit)
        cb_thread.start()
        assert in_logger_getter.wait(timeout=3.0)
        assert s.db_queue.qsize() == 0

        # Call stop() while callback thread is paused inside log_signal_batch getter
        s.stop()
        assert s._is_stopping is True
        assert s.db_queue.qsize() == 0

        allow_logger_continue.set()
        cb_thread.join(timeout=5.0)
        assert not cb_thread.is_alive()
        assert race_outcomes == [False]
        assert s.db_queue.qsize() == 0
        assert "interleaved_stop" not in s._monitored_stocks[key]["snapshot"]
        assert s._monitored_stocks[key]["below_nclose_count"] == 0
        assert "600000" not in s._inflight_code_slots

        # Part 2: Callback arriving after stop() has already completed
        late_fut = Future()
        late_fut.set_result(
            {
                "key": key,
                "code": "600000",
                "snapshot_updates": {"after_stop": True},
                "data_counter_updates": {"below_nclose_count": 77},
                "signal_item": {"code": "600000", "tag": "after_stop"},
                "status_item": {"code": "600000", "tag": "after_stop"},
                "db_sync_note": "after_stop",
            }
        )
        token = "600000_stop_tok"
        with s._lock:
            s._inflight_code_slots["600000"] = (token, late_fut, key)
            s._inflight_slot_meta[token] = (
                entry,
                1,
                entry["added_time"],
                entry["created_time"],
                entry["trade_date"],
                today_str,
            )
            s._pending_manual_codes.add("600000")
            s._pending_manual_code_contexts["600000"] = (df, None, "d")

        followup_calls = []
        s.process_data = lambda *a, **kw: followup_calls.append((a, kw))

        assert s._commit_and_release_single_stock_result(
            "600000", key, token, late_fut, is_late_callback=True
        ) is False
        assert "600000" not in s._inflight_code_slots
        assert token not in s._inflight_slot_meta
        assert "600000" not in s._pending_manual_codes
        assert "600000" not in s._pending_manual_code_contexts
        assert "after_stop" not in s._monitored_stocks[key]["snapshot"]
        assert s._monitored_stocks[key]["below_nclose_count"] == 0
        assert s.db_queue.empty() is True
        assert followup_calls == []
    finally:
        s.executor.shutdown(wait=True)
        s._coord_executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 6. Batch 3: refresh_tree Stage Timings & Bidding Panel Staged Init
# ---------------------------------------------------------------------------

def test_batch3_refresh_tree_stage_timings_and_bidding_panel_staged_init(tmp_path, monkeypatch):
    # Part A: refresh_tree granular stage timings & full current_df preservation
    samples = []

    class FakeTree(dict):
        def __init__(self, cols):
            super().__init__(columns=tuple(cols))
            self.bind = Mock()

    cols = ["code", "name", "trade"]
    render_calls = []
    owner = SimpleNamespace(
        current_cols=list(cols),
        tree=FakeTree(cols),
        tree_updater=SimpleNamespace(
            columns=list(cols),
            update=lambda frame, force_full=False: (render_calls.append((frame, force_full)) or (1, 0, 0)),
            restore_selection=Mock(),
        ),
        _use_incremental_update=True,
        select_code="600000",
        _update_count=0,
        perf_monitor=SimpleNamespace(record=Mock(), get_stats=lambda: {"total_count": 1}),
        update_status=Mock(),
        _request_column_width_adjustment=Mock(),
        _record_latency_sample=lambda stage, ms: samples.append((stage, ms)),
        reset_tree_columns=Mock(),
        on_tree_double_click=Mock(),
    )

    refresh_tree = _extract_method(
        "instock_MonitorTK.py",
        "StockMonitorApp",
        "refresh_tree",
        frame_fingerprint=lambda _f: 12345,
        same_fingerprint=lambda _a, _b: False,
        tk=SimpleNamespace(TclError=Exception),
    )

    full_df = pd.DataFrame(
        {
            "code": ["600000"],
            "name": ["PFYH"],
            "trade": [10.5],
            "percent": [2.3],
            "grade": [88.0],
            "extra_biz_col": ["kept"],
        },
        index=["600000"],
    )
    refresh_tree(owner, full_df, force=True, skip_sort=True)

    assert owner.current_df is full_df
    assert "extra_biz_col" in owner.current_df.columns
    assert len(render_calls) == 1
    assert "extra_biz_col" not in render_calls[0][0].columns
    stage_names = [s for s, _ms in samples]
    for expected_stage in (
        "refresh_tree_reindex",
        "refresh_tree_updater_submit",
        "refresh_tree_restore_selection",
        "refresh_tree_col_width",
        "refresh_tree_update_status",
    ):
        assert expected_stage in stage_names

    # Part B: SectorBiddingPanel preload_persistence_bundle + defer_finalize / finalize_deferred_init
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    import sector_bidding_panel as sbp_mod
    import linkage_service
    import global_favorites

    app = QApplication.instance() or QApplication([])

    win_cfg = tmp_path / "window_config.json"
    search_hist = tmp_path / "search_history.json"
    win_cfg.write_text(
        json.dumps(
            {
                sbp_mod.SETTINGS_SECTION: {
                    "score_threshold": 6.5,
                    "pct_min": 1.2,
                    "pct_max": 9.8,
                    "vol_ratio": 1.8,
                    "comparison_interval_min": 5,
                },
                sbp_mod.SETTINGS_SECTION + "_ui_state": {
                    "search_history": ["AI"],
                    "use_dragon_race": True,
                },
            }
        ),
        encoding="utf-8",
    )
    search_hist.write_text(
        json.dumps({"history1": [{"query": "percent > 3", "note": "Strong"}]}),
        encoding="utf-8",
    )

    monkeypatch.setattr(sbp_mod, "WINDOW_CONFIG_FILE", str(win_cfg))
    monkeypatch.setattr(sbp_mod, "SEARCH_HISTORY_FILE", str(search_hist))
    monkeypatch.setattr(
        sbp_mod.SectorBiddingPanel,
        "_get_config_file_path",
        lambda _self, _base, _scale=1.0: str(win_cfg),
    )
    monkeypatch.setattr(linkage_service, "get_link_manager", lambda: Mock())
    fake_fav_mgr = SimpleNamespace(
        version=0,
        set_config_path=Mock(),
        load_from_config=Mock(),
        get_favorite_sectors=lambda: [],
        get_favorite_stocks=lambda: [],
    )
    monkeypatch.setattr(global_favorites, "GlobalFavoriteManager", lambda: fake_fav_mgr)

    bundle = sbp_mod.SectorBiddingPanel.preload_persistence_bundle(scale=1.0)
    assert bundle["config_file_path"] == str(win_cfg)
    assert isinstance(bundle["window_config"], dict)
    assert isinstance(bundle["search_history_data"], dict)

    fake_detector = SimpleNamespace(
        _lock=threading.RLock(),
        comparison_interval=60,
        use_dragon_race=False,
        enable_log=False,
        score_threshold=2.0,
        sector_min_score=1.0,
        sector_score_threshold=0.0,
        strategies={
            "new_high": {"enabled": True},
            "ma_rebound": {"enabled": True},
            "surge_vol": {"enabled": True, "min_ratio": 1.5},
            "consecutive_up": {"enabled": True, "bars": 3},
            "pct_change": {"enabled": True, "min": 1.0, "max": 9.5},
            "amplitude": {"enabled": True, "min": 2.0},
        },
        _tick_series={},
        active_sectors={},
        daily_watchlist={},
        ensure_data_ready_async=Mock(),
        update_scores=Mock(),
        on_score_finished=None,
    )
    fake_main_win = SimpleNamespace(racing_detector=fake_detector, df_all=None)

    import builtins
    real_open = builtins.open
    opened_paths = []

    def spy_open(file, *args, **kwargs):
        f_str = str(file)
        if "window_config" in f_str or "search_history" in f_str:
            opened_paths.append(f_str)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy_open)

    panel = sbp_mod.SectorBiddingPanel(
        main_window=fake_main_win,
        allow_real_close=True,
        defer_finalize=True,
        preloaded_bundle=bundle,
    )
    try:
        assert panel._finalize_completed is False
        assert panel._is_initializing is True
        assert fake_detector.on_score_finished is None
        assert fake_detector.ensure_data_ready_async.call_count == 0
        assert not panel._worker.isRunning()
        assert opened_paths == []

        panel.finalize_deferred_init()
        assert panel._finalize_completed is True
        assert panel._is_initializing is False
        assert opened_paths == []  # zero redundant synchronous disk reads
        assert panel._search_history == ["AI"]
        assert fake_detector.use_dragon_race is True
        assert fake_detector.comparison_interval == 300
        assert fake_detector.on_score_finished == panel._on_score_finished_callback
        assert fake_detector.ensure_data_ready_async.call_count == 1

        # Idempotent second finalize call
        panel.finalize_deferred_init()
        assert fake_detector.ensure_data_ready_async.call_count == 1
    finally:
        try:
            panel._favorites_poll_timer.stop()
        except Exception:
            pass
        try:
            if panel._worker.isRunning():
                panel._worker.stop()
                panel._worker.quit()
                panel._worker.wait(2000)
        except Exception:
            pass
        panel.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# 7. Batch 4: Snapshot Read-Lock Isolation, Unchanged-Digest Skip & Worker Errors
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "missing_digests,stale_slot",
    [
        (("checkpoint_digest", "ui_digest"), None),
        (("checkpoint_digest",), "checkpoint"),
        (("ui_digest",), "ui"),
    ],
)
def test_batch4_legacy_manifest_rewrites_once_before_unchanged(tmp_path, missing_digests, stale_slot):
    import gzip
    import hashlib
    from ats import snapshot_codec as codec

    data = {"current_trade_date": "2026-11-16", "last_valid_ts": 1763270000.0}
    digest = hashlib.blake2b(codec.marshal.dumps(data, 4), digest_size=16).hexdigest()
    assert codec.commit_snapshot(data, str(tmp_path), True, digest)["success"]
    manifest_path = tmp_path / "hot_pool_2026-11-16.json"
    legacy = json.loads(manifest_path.read_text(encoding="utf-8"))
    for key in (*missing_digests, "checkpoint_bytes", "ui_bytes"):
        legacy.pop(key, None)
    manifest_path.write_text(json.dumps(legacy), encoding="utf-8")
    if stale_slot is not None:
        slot_path = tmp_path / legacy[stale_slot]
        stale_data = json.loads(gzip.decompress(slot_path.read_bytes()))
        stale_data["snapshot_revision"] = "different-generation"
        slot_path.write_bytes(gzip.compress(json.dumps(stale_data).encode("utf-8"), mtime=0))

    migrated = codec.commit_snapshot(data, str(tmp_path), True, digest)
    assert migrated["success"] and not migrated.get("unchanged")
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    assert manifest["snapshot_revision"] != legacy["snapshot_revision"]
    signatures = {}
    for key, ui_only in (("checkpoint", False), ("ui", True)):
        slot_path = tmp_path / manifest[key]
        raw = slot_path.read_bytes()
        assert manifest[key + "_digest"] == hashlib.blake2b(raw, digest_size=16).hexdigest()
        assert manifest[key + "_bytes"] == len(raw)
        restored = json.loads(codec.read_snapshot(manifest_bytes, str(tmp_path), ui_only))
        assert restored["snapshot_revision"] == manifest["snapshot_revision"]
        assert restored["last_valid_ts"] == data["last_valid_ts"]
        signatures[key] = (slot_path.stat().st_mtime_ns, raw)

    unchanged = codec.commit_snapshot(data, str(tmp_path), True, digest)
    assert unchanged["success"] and unchanged["unchanged"]
    assert unchanged["revision"] == migrated["revision"]
    assert manifest_path.read_bytes() == manifest_bytes
    for key, signature in signatures.items():
        slot_path = tmp_path / manifest[key]
        assert (slot_path.stat().st_mtime_ns, slot_path.read_bytes()) == signature


def test_batch4_snapshot_read_lock_unchanged_digest_skip_and_worker_error_classification(tmp_path, monkeypatch):
    from ats import snapshot_codec as codec
    from ats.fusion import hot_pool as hp

    state = hp.HotPoolState()
    state.notifications_enabled = False
    state.current_trade_date = "2026-11-16"
    state.last_valid_ts = 1763270000.0
    state.seats["000001"] = hp.StockSeatState(
        code="000001", trade_date="2026-11-16", seat="TREND_WATCH", price=10.5
    )
    state.observation_history = {
        "000001": [{"first_ts": 1.0, "last_ts": 1.0, "supported_buckets": [1]}]
    }

    # 1a. SnapshotLock.read_lock() must NOT increment epoch
    epoch_before = state._state_lock.epoch
    with state._state_lock.read_lock():
        assert state._state_lock.epoch == epoch_before
    assert state._state_lock.epoch == epoch_before

    # 1b. Calling create_ui_snapshot() during freeze_state() must NOT cause a false retry
    orig_snapshot_dict = state._snapshot_dict
    ui_snap_calls = []

    def snapshot_with_ui_read():
        if not ui_snap_calls:
            ui_snap_calls.append(True)
            ui_snap = state.create_ui_snapshot()
            assert ui_snap.seats["000001"].price == 10.5
        return orig_snapshot_dict()

    monkeypatch.setattr(state, "_snapshot_dict", snapshot_with_ui_read)
    frozen_ok, kind_ok, metrics_ok = codec.freeze_state(state)
    assert metrics_ok["retries"] == 0
    assert codec.thaw(frozen_ok, kind_ok)["last_valid_ts"] == state.last_valid_ts

    # 1c. A real mutating `with state._state_lock:` DOES increment epoch and trigger a retry
    mut_calls = []

    def snapshot_with_real_mutation():
        if not mut_calls:
            mut_calls.append(True)
            with state._state_lock:
                state.last_valid_ts += 1.0
        return orig_snapshot_dict()

    monkeypatch.setattr(state, "_snapshot_dict", snapshot_with_real_mutation)
    frozen_retry, kind_retry, metrics_retry = codec.freeze_state(state)
    assert metrics_retry["retries"] == 1
    assert codec.thaw(frozen_retry, kind_retry)["last_valid_ts"] == state.last_valid_ts
    monkeypatch.setattr(state, "_snapshot_dict", orig_snapshot_dict)

    # 2. save_hot_pool_state unchanged-digest IPC skip & re-commit triggers
    monkeypatch.setattr(hp, "_LAST_COMMITTED_SNAPSHOT_SIG", {})
    ipc_calls = []
    real_request = codec.client.request

    def spy_request(frozen, kind, directory, is_test, timeout=30, force_rewrite=False):
        ipc_calls.append((directory, is_test, force_rewrite))
        return real_request(frozen, kind, directory, is_test, timeout=timeout, force_rewrite=force_rewrite)

    monkeypatch.setattr(codec.client, "request", spy_request)

    assert hp.save_hot_pool_state(state, str(tmp_path)) is True
    assert len(ipc_calls) == 1
    assert not state._snapshot_metrics.get("skipped_worker_ipc")

    # Identical second call skips worker IPC
    assert hp.save_hot_pool_state(state, str(tmp_path)) is True
    assert len(ipc_calls) == 1
    assert state._snapshot_metrics.get("skipped_worker_ipc") is True

    # Mutating nested observation_history triggers re-commit
    with state._state_lock:
        state.observation_history["000001"][0]["last_ts"] = 2.0
    assert hp.save_hot_pool_state(state, str(tmp_path)) is True
    assert len(ipc_calls) == 2
    assert not state._snapshot_metrics.get("skipped_worker_ipc")

    # Identical call skips again
    assert hp.save_hot_pool_state(state, str(tmp_path)) is True
    assert len(ipc_calls) == 2
    assert state._snapshot_metrics.get("skipped_worker_ipc") is True

    # Modifying on-disk manifest invalidates cached signature and forces re-commit
    manifest_path = tmp_path / f"hot_pool_{state.current_trade_date}.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data["content_digest"] = "tampered_digest"
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

    assert hp.save_hot_pool_state(state, str(tmp_path)) is True
    assert len(ipc_calls) == 3
    assert not state._snapshot_metrics.get("skipped_worker_ipc")

    # 2b. Corrupting checkpoint or ui .json.gz file (while manifest content_digest is unchanged)
    # MUST NOT return unchanged=True or cache the corrupt file signature; must physically rewrite valid gzip!
    for target_key in ("checkpoint", "ui"):
        cur_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        gz_path = tmp_path / cur_manifest[target_key]
        gz_path.write_bytes(b"corrupted-not-a-valid-gzip-stream")
        prev_ipc_cnt = len(ipc_calls)
        assert hp.save_hot_pool_state(state, str(tmp_path)) is True
        assert len(ipc_calls) == prev_ipc_cnt + 1
        assert not state._snapshot_metrics.get("unchanged")
        assert not state._snapshot_metrics.get("skipped_worker_ipc")
        # Both full checkpoint and UI projection must load cleanly without BadGzipFile
        restored_full = hp.load_hot_pool_state(state.current_trade_date, str(tmp_path))
        restored_ui = hp.load_hot_pool_ui_state(state.current_trade_date, str(tmp_path))
        assert restored_full is not None and restored_full.seats["000001"].price == 10.5
        assert restored_ui is not None and restored_ui.seats["000001"].price == 10.5
        # Next identical save skips IPC and files remain valid
        assert hp.save_hot_pool_state(state, str(tmp_path)) is True
        assert state._snapshot_metrics.get("skipped_worker_ipc") is True
        assert hp.load_hot_pool_state(state.current_trade_date, str(tmp_path)) is not None
        assert hp.load_hot_pool_ui_state(state.current_trade_date, str(tmp_path)) is not None

    # 2c. worker_main must release thawed state before going idle (zero retention across requests)
    import io
    import struct
    import weakref

    class _TrackableDict(dict):
        pass

    weak_states = []
    retained_at_idle = []
    prev_alive_on_next_thaw = []
    orig_thaw = codec.thaw
    orig_commit = codec.commit_snapshot

    def tracking_thaw(frozen_bytes, codec_name):
        prev_alive_on_next_thaw.append(any(ref() is not None for ref in weak_states))
        d = _TrackableDict(orig_thaw(frozen_bytes, codec_name))
        weak_states.append(weakref.ref(d))
        return d

    def tracking_commit(data_obj, directory, is_test_flag, content_digest=None, force_rewrite=False):
        return dict(success=True, revision="r1", error_category="none", pipe_synced=True)

    frozen_req, codec_req, _ = codec.freeze_state(state)
    hdr_bytes = json.dumps(
        dict(length=len(frozen_req), codec=codec_req, directory=str(tmp_path), is_test=True)
    ).encode("utf-8")
    one_frame = struct.pack("!I", len(hdr_bytes)) + hdr_bytes + frozen_req

    class _StepInputStream:
        def __init__(self, frames):
            self._bufs = [io.BytesIO(f) for f in frames] + [io.BytesIO(struct.pack("!I", 0))]
            self._idx = 0

        def read(self, n):
            if self._idx > 0 and self._bufs[self._idx].tell() == 0 and len(retained_at_idle) < self._idx:
                retained_at_idle.append(weak_states[-1]() is not None)
            data_chunk = self._bufs[self._idx].read(n)
            if self._bufs[self._idx].tell() == len(self._bufs[self._idx].getvalue()):
                self._idx += 1
            return data_chunk

    with monkeypatch.context() as m_ctx:
        m_ctx.setattr(codec, "thaw", tracking_thaw)
        m_ctx.setattr(codec, "commit_snapshot", tracking_commit)
        m_ctx.setattr(codec.sys, "stdin", SimpleNamespace(buffer=_StepInputStream([one_frame, one_frame])))
        m_ctx.setattr(codec.sys, "stdout", SimpleNamespace(buffer=io.BytesIO()))
        assert codec.worker_main() == 0

    assert retained_at_idle == [False, False]
    assert prev_alive_on_next_thaw == [False, False]

    # 3. CodecClient / commit_snapshot business_reject classification & worker survival
    base_data = state._snapshot_dict()
    newer_data = dict(base_data, last_valid_ts=state.last_valid_ts + 100.0)
    older_data = dict(base_data, last_valid_ts=state.last_valid_ts - 10.0)
    newest_data = dict(base_data, last_valid_ts=state.last_valid_ts + 200.0)

    local_client = codec.CodecClient()
    try:
        frozen_newer, kind_newer = codec.marshal.dumps(newer_data, 4), "marshal"
        resp_newer = local_client.request(frozen_newer, kind_newer, str(tmp_path), True)
        assert resp_newer["success"] is True
        assert local_client.process is not None
        assert local_client.process.poll() is None
        worker_pid = local_client.process.pid

        # Direct commit_snapshot check
        direct_reject = codec.commit_snapshot(older_data, str(tmp_path), True)
        assert direct_reject["success"] is False
        assert direct_reject["error"] == "newer checkpoint already committed"
        assert direct_reject["error_category"] == "business_reject"
        assert direct_reject["pipe_synced"] is True

        # Subprocess CodecClient check: business_reject keeps pipe synced and worker alive
        frozen_older, kind_older = codec.marshal.dumps(older_data, 4), "marshal"
        resp_reject = local_client.request(frozen_older, kind_older, str(tmp_path), True)
        assert resp_reject["success"] is False
        assert resp_reject["error"] == "newer checkpoint already committed"
        assert resp_reject["error_category"] == "business_reject"
        assert resp_reject["pipe_synced"] is True
        assert local_client.process.poll() is None
        assert local_client.process.pid == worker_pid

        # Subsequent valid commit still reuses the exact same live worker PID
        frozen_newest, kind_newest = codec.marshal.dumps(newest_data, 4), "marshal"
        resp_newest = local_client.request(frozen_newest, kind_newest, str(tmp_path), True)
        assert resp_newest["success"] is True
        assert local_client.process.poll() is None
        assert local_client.process.pid == worker_pid
    finally:
        local_client.close()


# ---------------------------------------------------------------------------
# 8. Batch 2: IPC Full-Payload Reuse & Per-Port Sync Reason Tracking
# ---------------------------------------------------------------------------

def test_batch2_ipc_full_payload_reuse_and_port_sync_reasons():
    import pickle as real_pickle
    import socket as real_socket
    import struct as real_struct
    import uuid as real_uuid
    from tk_frame_fingerprint import (
        content_requires_send,
        has_sync_consumer,
        is_new_trade_snapshot,
        needs_full_for_null_or_rows,
        recover_blocked_sync_ports,
    )

    df_daily = _make_sample_df(("600000", "000001"))

    def _run_one_send_df_cycle(*, force_port_26670: bool):
        pickle_calls = []
        sent_frames = []
        samples = []

        class SpyPickle:
            HIGHEST_PROTOCOL = real_pickle.HIGHEST_PROTOCOL
            PickleError = real_pickle.PickleError

            @staticmethod
            def dumps(obj, protocol=None):
                pickle_calls.append(obj)
                return real_pickle.dumps(obj, protocol=protocol)

        class FakeSocket:
            def __init__(self, *_a, **_kw):
                self._addr = None

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def settimeout(self, _t):
                pass

            def connect(self, addr):
                self._addr = addr

            def sendall(self, data):
                sent_frames.append((self._addr, data))

        fake_socket_mod = SimpleNamespace(
            AF_INET=real_socket.AF_INET,
            SOCK_STREAM=real_socket.SOCK_STREAM,
            timeout=real_socket.timeout,
            socket=lambda *a, **kw: FakeSocket(*a, **kw),
        )

        owner = SimpleNamespace(
            _send_sync_lock=threading.Lock(),
            _df_sync_running=True,
            _send_df_wake_event=threading.Event(),
            _ipc_sync_state_lock=threading.RLock(),
            _vis_enabled_cache=False,
            _cold_start=True,
            _force_full_sync_pending=True,
            _last_forced_sync_time=0.0,
            _stream_subscribers={
                26670: {
                    "name": "ATS_Terminal",
                    "active": True,
                    "subscribed": True,
                    "last_try": 0.0,
                    "is_static": True,
                    "fail_count": 0,
                }
            },
            _force_sync_26670=force_port_26670,
            _force_sync_blocked_26670=False,
            _temp_dynamic_ports=set(),
            global_values=SimpleNamespace(getkey=lambda _k: "d"),
            df_all=df_daily,
            market_bus=SimpleNamespace(
                get_latest_dual=lambda since_version=-1: (
                    1,
                    df_daily,
                    df_daily,
                    time.time(),
                    df_daily,
                    df_daily,
                )
            ),
            viz_conn=None,
            qt_process=None,
            realtime_service=None,
            racing_detector=None,
            sync_version=0,
            sync_version_daily=0,
            _send_linkage_quotes_to_ats=lambda: False,
            _record_latency_sample=lambda stage, ms: samples.append((stage, ms)),
        )

        def _stop_after_cycle(**_kw):
            owner._df_sync_running = False

        fake_cct = SimpleNamespace(
            get_work_time=lambda: True,
            get_today=lambda: "2026-11-16",
            get_trade_date_status=lambda: True,
            duration_sleep_time=300.0,
            print_timing_summary_filter=_stop_after_cycle,
        )

        class FakeTimedCtx:
            def __init__(self, *_a, **_kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def record_elapsed(self, _ms):
                pass

        send_df = _extract_method(
            "instock_MonitorTK.py",
            "StockMonitorApp",
            "send_df",
            datetime=datetime.datetime,
            pickle=SpyPickle,
            struct=real_struct,
            socket=fake_socket_mod,
            uuid=real_uuid,
            cct=fake_cct,
            timed_ctx=FakeTimedCtx,
            send_content_fingerprint=lambda _df: b"fp_daily_v1",
            is_new_trade_snapshot=is_new_trade_snapshot,
            needs_full_for_null_or_rows=needs_full_for_null_or_rows,
            content_requires_send=content_requires_send,
            has_sync_consumer=has_sync_consumer,
            recover_blocked_sync_ports=recover_blocked_sync_ports,
        )

        send_df(owner)
        return owner, pickle_calls, sent_frames, samples

    # Case 1: Port 26670 explicitly forced (`forced_port`) + is_forced=True
    owner1, pickles1, frames1, samples1 = _run_one_send_df_cycle(force_port_26670=True)
    assert len(pickles1) == 1
    assert ("ipc_serialize:daily_full_reused", 0.0) in samples1
    assert "ipc_serialize:daily_full" not in [s for s, _ in samples1]
    assert owner1._last_sync_reason_26670 == "forced_port"
    assert len(frames1) == 1
    assert frames1[0][0] == ("127.0.0.1", 26670)
    wire = frames1[0][1]
    assert wire[:4] == b"DATA"
    cmd, pkg = real_pickle.loads(wire[8:])
    assert cmd == "UPDATE_DF_DATA"
    assert pkg["type"] == "UPDATE_DF_ALL"
    assert pkg["resample"] == "d"

    # Case 2: Port 26670 not individually forced, daily full fallback (`daily_full_fallback`) + is_forced=True
    owner2, pickles2, frames2, samples2 = _run_one_send_df_cycle(force_port_26670=False)
    assert len(pickles2) == 1
    assert ("ipc_serialize:daily_full_reused", 0.0) in samples2
    assert owner2._last_sync_reason_26670 == "daily_full_fallback"
    assert len(frames2) == 1


def test_20261118_comprehensive_tk_and_snapshot_optimizations(tmp_path, monkeypatch):
    import math
    from ats import snapshot_codec as codec
    from ats.fusion import hot_pool as hp
    from realtime_data_service import MinuteKlineCache, KLineItem

    # 1. Verify streaming nonfinite handling in _json_blocks / commit_snapshot without full-tree _encode_nonfinite
    monkeypatch.setattr(
        codec,
        "_encode_nonfinite",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("full-tree _encode_nonfinite must not run")),
    )
    state = hp.HotPoolState()
    state.current_trade_date = "2026-11-18"
    state.last_valid_ts = 1763431200.0
    state.seats["000001"] = hp.StockSeatState(
        "000001",
        "2026-11-18",
        seat="TREND_WATCH",
        price=10.5,
        evidence={"freshness": "same_day", "ratio": float("nan"), "vals": [1.0, float("inf")]},
    )
    state.observation_history = {
        "000001": [
            {
                "trade_date": "2026-11-17",
                "first_ts": 100.0,
                "last_ts": 200.0,
                "score": 80.0,
                "stage": "TREND_HOLD",
                "supported_buckets": [1, 2],
                "changes": [{"ts": 100.0, "stage": "TREND_HOLD"}],
                "strength": {"score": 80.0, "stage": "TREND_HOLD"},
            }
        ]
    }
    res = codec.commit_snapshot(state.to_dict(), str(tmp_path), True)
    assert res["success"] is True
    assert res["nonfinite_count"] == 2
    restored = hp.load_hot_pool_state("2026-11-18", str(tmp_path))
    assert math.isnan(restored.seats["000001"].evidence["ratio"])
    assert math.isinf(restored.seats["000001"].evidence["vals"][1])
    assert "000001" in codec._OBS_JSON_BLOCK_CACHE
    assert "000001" in codec._UI_OBS_JSON_BLOCK_CACHE

    # 2. Verify MinuteKlineCache._get_daily_stats populates _twap_stats_cache on first call
    kc = MinuteKlineCache(max_len=60)
    kc._update_internal("000001", 10.5, 1000.0, 1763431200, hhmm=1000)
    stats1 = kc._get_daily_stats("000001")
    assert "000001" in kc._twap_stats_cache
    assert kc._get_daily_stats("000001") is stats1

