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
import tkinter as tk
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

def _run_send_df_once(resample: str, same_bus_object: bool, trade_day_rollover: bool = False,
                      period_sequence=False, force_second=False):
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
                if period_sequence and len(self.sent) < 3:
                    if force_second and len(self.sent) == 1:
                        self.owner._force_full_sync_pending = True
                else:
                    self.owner._df_sync_running = False

        conn = FakeConn(owner)
        owner.viz_conn = (conn, None)
        owner.qt_process = StopLoop(owner)
        if period_sequence:
            changed_res = df_res.copy()
            changed_res.loc['000001', 'trade'] += 1
            frames = [(df_daily, 'd'), (df_res, resample), (changed_res, resample)]
            def read_period_frame(since_version=0):
                i = min(len(conn.sent), len(frames) - 1)
                frame, period = frames[i]
                version = 42 + i
                if version <= since_version:
                    return None
                return (version, df_daily, df_daily, time.time(), frame, frame, period)
            owner.market_bus.get_latest_dual_with_context = read_period_frame

        import contextlib
        import pickle
        import struct
        import uuid

        @contextlib.contextmanager
        def noop_ctx(*_a, **_kw):
            yield

        fake_clock = time
        if period_sequence:
            ticks = iter(range(int(time.time()), int(time.time()) + 1000000, 400))
            class SenderStalled(BaseException):
                pass
            def no_sleep(_seconds):
                raise SenderStalled('sender unexpectedly stalled')
            waits = []
            def bounded_wait(timeout=None):
                waits.append(timeout)
                if len(waits) > 5:
                    raise SenderStalled('sender exceeded bounded waits')
            fake_clock = SimpleNamespace(time=lambda: next(ticks), monotonic=time.monotonic,
                                         perf_counter=time.perf_counter, sleep=no_sleep)
            owner._send_df_wake_event = SimpleNamespace(wait=bounded_wait, clear=lambda: None)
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
            _ats_perf_enabled=False,
            time=fake_clock,
            has_sync_consumer=has_sync_consumer,
            recover_blocked_sync_ports=recover_blocked_sync_ports,
            is_new_trade_snapshot=is_new_trade_snapshot,
            send_content_fingerprint=spy_send_fp,
            needs_full_for_null_or_rows=needs_full_for_null_or_rows,
            content_requires_send=content_requires_send,
        )
        if period_sequence:
            send_df_fn.__globals__['logger'].exception.side_effect = (
                lambda *args, **kwargs: (_ for _ in ()).throw(SenderStalled(str(args)))
            )
        send_df_fn(owner)
        return owner, df_daily, df_res, twap_calls, fp_calls, conn.sent
    finally:
        if orig_rds is None:
            sys.modules.pop("realtime_data_service", None)
        else:
            sys.modules["realtime_data_service"] = orig_rds


@pytest.mark.parametrize('force_second', [False, True])
def test_send_df_period_fallback_full_then_diff(force_second):
    _, _, _, _, _, sent = _run_send_df_once('w', False, period_sequence=True,
                                             force_second=force_second)
    packages = [item[1] for item in sent]
    assert [(p['resample'], p['type']) for p in packages] == [
        ('d', 'UPDATE_DF_ALL'), ('w', 'UPDATE_DF_ALL'), ('w', 'UPDATE_DF_DIFF')]
    assert packages[0]['data'].loc['000001', 'trade'] == 10.
    assert packages[1]['data'].loc['000001', 'trade'] == 11.
    assert packages[2]['data'].loc['000001', 'trade'] == 12.
    assert [p['ver'] for p in packages] == [0, 1, 2]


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
        assert not hasattr(panel, 'watchlist_table')

        panel.finalize_deferred_init()
        assert panel._finalize_completed is True
        assert hasattr(panel, 'watchlist_table')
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

    # Closing between stages must not save incomplete state or unsubscribe the
    # shared detector, and a late finalize must not restart the panel.
    callback = Mock()
    fake_detector.on_score_finished = callback
    pending = sbp_mod.SectorBiddingPanel(
        main_window=fake_main_win, allow_real_close=True,
        defer_finalize=True, preloaded_bundle=bundle,
    )
    pending.close()
    assert pending._panel_closing
    assert fake_detector.on_score_finished is callback
    pending.finalize_deferred_init()
    assert not pending._finalize_completed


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
            _ats_perf_enabled=False,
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


def _send_df_source_null_helpers():
    from tk_frame_fingerprint import needs_full_for_null_or_rows
    ns = {"needs_full_for_null_or_rows": needs_full_for_null_or_rows}
    for name in ("_align_prev_index", "_prep_for_null_check", "_needs_source_full"):
        fn = next(n for n in ast.walk(_source_tree("instock_MonitorTK.py"))
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "send_df_null_helpers", "exec"), ns)
    return ns


@pytest.mark.parametrize("ui", [False, True])
@pytest.mark.parametrize("field", ["signals", "strength", "supported_buckets", "changes", "future_field"])
def test_review_snapshot_cache_preserves_nested_and_same_length_edits(ui, field):
    from ats import snapshot_codec as codec
    codec._OBS_JSON_BLOCK_CACHE.clear()
    codec._UI_OBS_JSON_BLOCK_CACHE.clear()
    row = dict(trade_date="2026-11-18", last_ts=100, score=80,
               signals={"gradient": {"last_ts": 100, "evidence": {"tier": 2}}},
               strength={"score": 80}, supported_buckets=[1, 2],
               changes=[{"stage": "A"}], future_field={"status": "old"})
    data = {"observation_history": {"000001": [row]}}
    list(codec._json_blocks(data, ui_obs_projection=ui))
    if field == "signals":
        row[field]["gradient"].update(last_ts=110, evidence={"tier": 4})
    elif field == "strength":
        row[field]["score"] = 90
    elif field == "supported_buckets":
        row[field][0] = 3
    elif field == "changes":
        row[field][0]["stage"] = "B"
    else:
        row[field]["status"] = "new"
    actual = json.loads(b"".join(codec._json_blocks(data, ui_obs_projection=ui)))
    expected = codec.ui_projection(data) if ui else data
    assert actual["observation_history"] == expected["observation_history"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_review_snapshot_cache_nonfinite_transition_roundtrip(tmp_path, value):
    import math
    from ats import snapshot_codec as codec
    data = dict(current_trade_date="2026-11-18", last_valid_ts=100.0,
                observation_history={"000001": [dict(trade_date="2026-11-18", strength={"score": 80})]})
    codec.commit_snapshot(data, str(tmp_path), True)
    data["last_valid_ts"] = 110.0
    data["observation_history"]["000001"][0]["strength"]["score"] = value
    result = codec.commit_snapshot(data, str(tmp_path), True)
    assert result["nonfinite_count"] == 1
    raw = (tmp_path / "hot_pool_2026-11-18.json").read_text(encoding="utf-8")
    for ui in (False, True):
        _, restored = codec.read_snapshot(raw, str(tmp_path), ui, return_data=True)
        actual = codec.restore_nonfinite(restored)["observation_history"]["000001"][0]["strength"]["score"]
        assert math.isnan(actual) if math.isnan(value) else actual == value


def test_review_snapshot_cache_has_byte_budget(monkeypatch):
    from ats import snapshot_codec as codec
    monkeypatch.setattr(codec, "_OBS_BLOCK_CACHE_MAX_BYTES", 512)
    codec._OBS_JSON_BLOCK_CACHE.clear()
    codec._UI_OBS_JSON_BLOCK_CACHE.clear()
    data = {"observation_history": {str(i).zfill(6): [{"evidence": "x" * 200}] for i in range(20)}}
    for ui, cache in ((False, codec._OBS_JSON_BLOCK_CACHE), (True, codec._UI_OBS_JSON_BLOCK_CACHE)):
        actual = json.loads(b"".join(codec._json_blocks(data, ui_obs_projection=ui)))
        assert actual["observation_history"] == data["observation_history"]
        assert cache.bytes_used == sum(len(entry[1]) for entry in cache.values()) <= 512
        cache.clear()
        assert cache.bytes_used == 0


@pytest.mark.parametrize("ui", [False, True])
@pytest.mark.parametrize("budget_kind", ["bytes", "count"])
def test_startup_review_history_cache_survives_market_scans(monkeypatch, ui, budget_kind):
    from ats import snapshot_codec as codec
    monkeypatch.setattr(codec, "_OBS_BLOCK_CACHE_MAX_BYTES", 1400 if budget_kind == "bytes" else 100000)
    monkeypatch.setattr(codec, "_OBS_BLOCK_CACHE_MAX", 8192 if budget_kind == "bytes" else 3)
    cache = codec._ObservationBlockCache()
    monkeypatch.setattr(codec, "_UI_OBS_JSON_BLOCK_CACHE" if ui else "_OBS_JSON_BLOCK_CACHE", cache)
    history = {f"{i:06d}": [dict(score=i, signals={"evidence": "x" * 200},
                                strength={"score": i}, supported_buckets=[1, 2])]
               for i in range(20)}
    decoded = []
    original_loads = codec.marshal.loads

    def load_rows(raw):
        decoded.append(True)
        return original_loads(raw)

    monkeypatch.setattr(codec.marshal, "loads", load_rows)

    def encode():
        data = dict(observation_history={c: codec._FrozenRows(codec.marshal.dumps(rows, 4))
                                         for c, rows in history.items()})
        actual = json.loads(b"".join(codec._json_blocks(data, ui_obs_projection=ui)))
        expected = codec.ui_projection(dict(observation_history=history)) if ui else dict(observation_history=history)
        assert actual["observation_history"] == expected["observation_history"]
        assert cache.bytes_used == sum(len(item[1]) for item in cache.values())
        assert cache.bytes_used <= codec._OBS_BLOCK_CACHE_MAX_BYTES
        assert len(cache) <= codec._OBS_BLOCK_CACHE_MAX

    encode()
    retained = set(cache)
    assert 0 < len(retained) < len(history)
    for _ in range(3):
        count = len(decoded)
        encode()
        assert len(decoded) - count == len(history) - len(retained)
        assert set(cache) == retained
    # Replacing a resident block must never reuse its old nested evidence.
    history[next(iter(retained))][0]["signals"]["evidence"] = "y" * 210
    encode()
    history[next(iter(retained))][0]["signals"]["evidence"] = "z" * 100000
    encode()
    # Deleted stocks must release their budget, including an entirely new universe.
    history = {"999999": [dict(score=5, signals={"evidence": "new-universe"})]}
    encode()
    assert set(cache) == {"999999"}
    count = len(decoded)
    encode()
    assert len(decoded) == count
    history.clear()
    encode()
    assert not cache and cache.bytes_used == 0


@pytest.mark.parametrize("layout", ["named", "unnamed", "unnamed_code_column", "range", "conflicting_column", "duplicates"])
def test_startup_review_daily_lookup_uses_code_index_and_preserves_column_fallback(monkeypatch, layout):
    from realtime_data_service import MinuteKlineCache
    rows = pd.DataFrame(dict(ma5d=[12., 22.], ma10d=[11., 21.], ma20d=[10., 20.],
                             ma60d=[8., 18.], close=[12., 22.], low=[11., 21.], dff3=[30., 40.]),
                        index=["000001", "000002"])
    reference = rows.copy()
    reference.index.name = "code"
    expected = MinuteKlineCache(max_len=60).calculate_stock_daily_indicators("000001", df=reference)
    assert expected is not None
    if layout == "named":
        rows.index.name = "code"
    elif layout == "unnamed_code_column":
        rows["code"] = rows.index
    elif layout == "range":
        rows["code"] = rows.index
        rows = rows.reset_index(drop=True)
    elif layout == "conflicting_column":
        rows["code"] = ["000002", "000001"]
        expected = MinuteKlineCache(max_len=60).calculate_stock_daily_indicators("000002", df=reference)
    elif layout == "duplicates":
        rows.index = ["000001", "000001"]
    comparisons = []
    original_eq = pd.Series.__eq__

    def compare(series, other):
        if series.name == "code": comparisons.append(True)
        return original_eq(series, other)

    monkeypatch.setattr(pd.Series, "__eq__", compare)
    actual = MinuteKlineCache(max_len=60).calculate_stock_daily_indicators("000001", df=rows)
    assert actual == expected
    if layout in ("named", "unnamed", "unnamed_code_column", "duplicates"):
        assert not comparisons, "code-index lookup regressed to a full-column scan"
    else:
        assert comparisons, "column fallback must still locate the correct stock"


def test_startup_review_standalone_audit_probes_complete_with_current_interfaces(capsys):
    import runpy
    probes = runpy.run_path(str(ROOT / ".tk_review_validation" / "20261118_tk_performance_audit_probe.py"))
    for name in ("observation_cache", "daily_stats_backfill", "score_callback_coverage",
                 "null_preflight", "sina_cache_contract", "turnover_checkpoint", "wave_initial_admission"):
        probes[name]()
    results = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"probe":')]
    by_name = {result["probe"]: result for result in results}
    assert by_name["score_callback_coverage"]["new_callback_evaluated"] == ["000001"]
    assert by_name["daily_stats_gap_backfill"]["stale"] is False
    assert by_name["raw_source_null_preflight"]["invalidated"] is True
    assert by_name["raw_source_null_preflight"]["unchanged_missing"] is False
    assert by_name["sina_cache_file_identity"]["loader_calls"] == 1
    assert by_name["sina_cache_partial_fallback"]["returned_partial"] is False
    saved = by_name["turnover_checkpoint_pruning"]
    assert saved["saved_codes"] == saved["original_codes"]
    assert saved["uninterrupted_samples"] == saved["restarted_samples"]


def test_review_wave_discovery_keeps_pool_outsiders_and_releases_kline_lock():
    from realtime_data_service import MinuteKlineCache
    kc = MinuteKlineCache(max_len=60)
    calls = []

    def indicators(*_a, **_kw):
        assert not kc._lock._is_owned(), "state-machine evaluation still holds K-line writer lock"
        calls.append(True)
        return dict(is_strong_trend=True, structure_type="MA20整理", dff3=3.0, dff2=1.0, name="synthetic")

    kc.calculate_stock_daily_indicators = indicators
    start = int(datetime.datetime.now().replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
    for i in range(11):
        kc._update_internal("000001", 10.0, 1000 + i * 100, start + i * 60, hhmm=1000 + i)
    assert "000001" in kc.get_v_reversal_pool()
    assert kc.get_consolidation_flags("000001")["phase"] == "CONSOLIDATING"
    assert calls


def test_review_batch_callback_preserves_every_tick_even_when_scoreloop_busy():
    from bidding_momentum_detector import BiddingMomentumDetector
    owner = BiddingMomentumDetector.__new__(BiddingMomentumDetector)
    owner._lock = threading.RLock()
    tick = SimpleNamespace(current_pct=1.0, vol_ratio=1.0, push_kline=Mock())
    owner._tick_series = {"000001": tick}
    owner._score_active = True
    owner._evaluate_code = Mock()
    for price in (10.0, 10.1, 10.0):
        owner._on_tick_from_batch("000001", {"close": price})
    assert tick.push_kline.call_count == owner._evaluate_code.call_count == 3
    assert [call.args[0]["close"] for call in tick.push_kline.call_args_list] == [10.0, 10.1, 10.0]
    owner._evaluate_code.assert_called_with("000001")


@pytest.mark.parametrize("historical", [False, True])
def test_review_twap_gap_merge_and_dictionary_restore_invalidate_stats(historical):
    from realtime_data_service import MinuteKlineCache
    kc = MinuteKlineCache(max_len=2)
    start = datetime.datetime.now().replace(hour=9, minute=30, second=0, microsecond=0)
    if historical:
        start -= datetime.timedelta(days=1)

    def frame(points):
        return pd.DataFrame([dict(code="000001", time=start.timestamp() + offset, open=price,
                                  high=price, low=price, close=price, volume=100,
                                  cum_vol_start=0) for offset, price in points])

    day = start.strftime("%Y-%m-%d")
    kc.from_dataframe(frame([(0, 10), (120, 20)]))
    first = kc._get_daily_stats("000001")
    assert first[0][day] == 15
    assert kc._get_daily_stats("000001") is first
    kc.from_dataframe(frame([(60, 30)]), merge=True)
    second = kc._get_daily_stats("000001")
    assert second[0][day] == 25
    replacement = frame([(60, 50), (120, 20)]).to_dict("records")
    kc.from_dict({"000001": replacement}, merge=True)
    assert kc._get_daily_stats("000001")[0][day] == 35


def test_review_sina_history_uses_versioned_cache_and_never_partial_fallback(monkeypatch):
    from JSONData.sina_data import Sina
    owner = Sina.__new__(Sina)
    first, second = pd.DataFrame({"close": [10.0]}), pd.DataFrame({"close": [20.0]})
    loader = Mock(side_effect=[first, second, None])
    monkeypatch.setattr(h5a, "load_hdf_db", loader)
    assert owner._get_or_load_multiindex_hist("sina_MultiIndex_data_a", "all_20") is first
    assert owner._get_or_load_multiindex_hist("sina_MultiIndex_data_b", "all_20") is second
    assert owner._get_or_load_multiindex_hist("sina_MultiIndex_data_a", "all_20") is None
    for call in loader.call_args_list:
        assert call.kwargs == {"timelimit": False, "MultiIndex": True, "_share_cache": True}


@pytest.mark.parametrize("column", ["vwap", "twap", "nclose", "real_vwap_status"])
def test_review_source_null_gate_keeps_real_invalidations_and_ignores_enrichment(column):
    gate = _send_df_source_null_helpers()["_needs_source_full"]
    raw = pd.DataFrame({"trade": [10., 20.], column: [10.1, 20.1]}, index=["000001", "000002"])
    current = raw.copy()
    current.loc["000001", column] = float("nan")
    assert gate(raw.isna(), raw, current)
    assert gate(None, raw, current)  # Conservative transition from old in-memory baselines.
    assert not gate(raw.isna(), raw, raw.iloc[::-1])
    assert gate(raw.isna(), raw, raw.iloc[:1])
    source_nulls = current.isna()
    enriched_previous = raw.copy()
    assert not gate(source_nulls, enriched_previous, current)


@pytest.mark.parametrize("count", [200, 201])
def test_review_checkpoint_keeps_inactive_turnover_continuity(count):
    from ats.fusion.hot_pool import HotPoolState, CandidateActivation
    from ats.fusion.local_turnover import advance
    state = HotPoolState()
    state.current_trade_date = "2026-11-18"
    start = datetime.datetime(2026, 11, 18, 10).timestamp()
    previous = None
    for i in range(10):
        stamp = start + i * 60
        previous = advance(previous, dict(ts=stamp, price=10 + i * .01, amount=1000 + i * 100,
                                          volume=100 + i * 10, source="synthetic"), stamp)
    state.local_turnover_state = {str(i).zfill(6): previous.copy() for i in range(count)}
    state.candidates["000000"] = CandidateActivation("000000", "2026-11-18", start,
                                                    "fused_signal", "probe", "industry:A")
    restored = HotPoolState.from_dict(state.to_dict())
    assert restored.local_turnover_state == state.local_turnover_state
    quote = dict(ts=start + 600, price=10.10, amount=2000, volume=200, source="synthetic")
    uninterrupted = advance(state.local_turnover_state["000001"], quote, quote["ts"])
    resumed = advance(restored.local_turnover_state["000001"], quote, quote["ts"])
    assert uninterrupted == resumed
    assert resumed["continuous_positive"] is True


def test_review_twap_frame_cache_checks_symbols_and_mutation_generation(monkeypatch):
    import realtime_data_service as service
    monkeypatch.setattr(service.cct, "get_trade_date_status", lambda: True)
    monkeypatch.setattr(service.time, "monotonic", lambda: 1000.0)
    kc = service.MinuteKlineCache(max_len=2)
    kc.get_daily_twap_relative = Mock(side_effect=lambda code: {"nclose": 15.0 if code == "000001" else 25.0})
    first = pd.DataFrame({"code": ["000001"], "trade": [1.0]})
    second = pd.DataFrame({"code": ["000002"], "trade": [1.0]})
    kc.attach_multiday_twap_to_df(first)
    kc.attach_multiday_twap_to_df(second)
    assert first["nclose"].iloc[0] == 15.0
    assert second["nclose"].iloc[0] == 25.0
    kc.get_daily_twap_relative = Mock(return_value={"nclose": 35.0})
    # A concurrent K-line mutation during map construction must not make a
    # previously built generation reusable for the new data.
    kc._cached_twap_maps_dict = None

    def mutate_during_build(_code):
        kc._daily_stats_version += 1
        return {"nclose": 30.0}

    kc.get_daily_twap_relative.side_effect = mutate_during_build
    kc.attach_multiday_twap_to_df(pd.DataFrame({"code": ["000002"], "trade": [1.0]}))
    kc.get_daily_twap_relative.side_effect = None
    latest = pd.DataFrame({"code": ["000002"], "trade": [1.0]})
    kc.attach_multiday_twap_to_df(latest)
    assert latest["nclose"].iloc[0] == 35.0


def test_review_twap_gap_merge_reaches_dataframe_before_ttl(monkeypatch):
    import realtime_data_service as service
    monkeypatch.setattr(service.cct, "get_trade_date_status", lambda: True)
    monkeypatch.setattr(service.time, "monotonic", lambda: 1000.0)
    kc = service.MinuteKlineCache(max_len=2)
    start = datetime.datetime.now().replace(hour=9, minute=30, second=0, microsecond=0).timestamp()

    def frame(points):
        return pd.DataFrame([dict(code="000001", time=start + offset, open=price, high=price,
                                  low=price, close=price, volume=100, cum_vol_start=0)
                             for offset, price in points])

    kc.from_dataframe(frame([(0, 10), (120, 20)]))
    before = pd.DataFrame({"code": ["000001"], "trade": [20.0]})
    kc.attach_multiday_twap_to_df(before)
    assert before["nclose"].iloc[0] == 15.0
    kc.from_dataframe(frame([(60, 30)]), merge=True)
    after = pd.DataFrame({"code": ["000001"], "trade": [20.0]})
    kc.attach_multiday_twap_to_df(after)
    assert after["nclose"].iloc[0] == 25.0


def test_review_batch_enriches_once_and_retains_unsampled_frame_changes():
    from realtime_data_service import MinuteKlineCache
    kc = MinuteKlineCache(simulation_mode=True)
    kc.attach_multiday_twap_to_df = Mock(side_effect=lambda df: df)
    first = pd.DataFrame({"code": ["000001", "000002", "000003", "000004"],
                          "close": [10.] * 4, "percent": [1.] * 4, "volume": [100.] * 4})
    second = first.copy()
    second.loc[1, "percent"] = 2.0
    kc.update_batch(first, {})
    kc.update_batch(second, {})
    assert kc.attach_multiday_twap_to_df.call_count == 2
    assert kc._df_all_cache.loc[1, "percent"] == 2.0


def test_review_shadow_keeps_fifteen_second_recovery_window(tmp_path, monkeypatch):
    from ats.fusion.shadow import FusionShadow
    from ats.fusion.hot_pool import HotPoolState
    import ats.fusion.hot_pool as hot_pool
    import ats.fusion.context as context
    now = datetime.datetime(2026, 11, 18, 10).timestamp()
    state = HotPoolState()
    state.current_trade_date = "2026-11-18"
    state.last_valid_ts = now
    monkeypatch.setattr(state, "step_frame", lambda **kw: None)
    monkeypatch.setattr(context, "get_daily_context", lambda: None)
    save = Mock()
    monkeypatch.setattr(hot_pool, "save_hot_pool_state_async", save)
    shadow = FusionShadow(root=str(tmp_path))
    assert shadow._hot_pool_save_interval == 60.0
    shadow.hot_pool = state
    shadow._hot_pool_seeded_day = "2026-11-18"
    shadow._last_hot_pool_save_ts = now
    for offset in (30, 62, 125):
        df = pd.DataFrame({"trade": [10.0], "percent": [1.0], "timestamp": [now + offset]},
                          index=["000001"])
        shadow.step_hot_pool(df, now + offset)
    # 30s skipped under 60s window; 62s and 125s trigger RAMDisk checkpoint saves
    assert save.call_count == 2


def test_ssd_protection_offhours_and_ramdisk_mirror_and_batch_sql(tmp_path, monkeypatch):
    import sqlite3
    import ats.fusion.hot_pool as hp
    import ats.fusion.shadow_io as shadow_io
    from ats.fusion.shadow import FusionShadow
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    # 1. DataPublisher.save_cache: post-close allows at most 1 final save per day and stops off-hours repeat writes
    save_fn = _extract_method(
        "realtime_data_service.py", "DataPublisher", "save_cache",
        time=SimpleNamespace(time=lambda: 5000.0),
        datetime=SimpleNamespace(now=lambda: SimpleNamespace(strftime=lambda fmt: "2026-11-19" if fmt == "%Y-%m-%d" else "1520", weekday=lambda: 3)),
        timed_ctx=lambda *a, **kw: nullcontext(),
    )
    cache = MagicMock()
    cache.__len__.return_value = 1500
    cache._is_dirty = True
    cache.save_cache.return_value = True
    owner = SimpleNamespace(_save_lock=threading.Lock(), kline_cache=cache,
                            _save_interval=300, _last_save_ts=4000.0, _post_close_saved_date="",
                            _is_recovered_empty=False, _stop_event=threading.Event(),
                            _cache_path=str(tmp_path / "kline.pkl"), cache_slot=None)
    save_fn(owner)
    assert cache.save_cache.call_count == 1
    assert owner._post_close_saved_date == "2026-11-19"
    # Second call in off-hours (even if _is_dirty stays True) must NOT write again
    save_fn(owner)
    assert cache.save_cache.call_count == 1

    # 2. FusionShadow.step_hot_pool in off-hours performs only 1 final write per day
    now_night = datetime.datetime(2026, 11, 19, 20, 0).timestamp()
    st = hp.HotPoolState()
    st.current_trade_date = "2026-11-19"
    st.last_valid_ts = now_night
    monkeypatch.setattr(st, "step_frame", lambda **kw: None)
    import ats.fusion.context as ctx_mod
    monkeypatch.setattr(ctx_mod, "get_daily_context", lambda: None)
    calls = []
    monkeypatch.setattr(hp, "save_hot_pool_state_async", lambda *a, **kw: calls.append(a))
    sh = FusionShadow(root=str(tmp_path))
    sh.hot_pool = st
    sh._hot_pool_seeded_day = "2026-11-19"
    df_night = pd.DataFrame({"trade": [10.0], "percent": [1.0], "timestamp": [now_night]}, index=["000001"])
    sh.step_hot_pool(df_night, now_night)
    sh.step_hot_pool(df_night, now_night + 120.0)
    assert len(calls) == 1

    # 3. HotPool RAMDisk primary write + flush_hot_pool_saves SSD mirror
    ram_dir = tmp_path / "ram_hot_pool"
    local_dir = tmp_path / "local_hot_pool"
    monkeypatch.setattr(shadow_io, "ram_directory", lambda _: str(ram_dir))
    monkeypatch.setattr(hp, "_TEST_ALLOW_RAMDISK_MIRROR", True)
    hp._LAST_LOCAL_MIRROR_TS.clear()
    hp._ACTIVE_RAM_LOCAL_PAIRS.clear()
    hp._CLOSED_MIRROR_REVISION.clear()
    st2 = hp.HotPoolState()
    st2.current_trade_date = "2026-11-19"
    st2.last_valid_ts = 1763517600.0
    monkeypatch.setattr(hp, "_should_mirror_to_local", lambda *a, **kw: bool(hp._FORCE_LOCAL_MIRROR))
    assert hp._commit_hot_pool_snapshot(st2, log_dir=str(local_dir)) is True
    assert (ram_dir / "hot_pool_2026-11-19.json").exists()
    assert not (local_dir / "hot_pool_2026-11-19.json").exists()
    assert hp.flush_hot_pool_saves(timeout=5.0) is True
    assert (local_dir / "hot_pool_2026-11-19.json").exists()

    # 4. TradingLogger.log_voice_alert_configs_batch updates multiple monitors in 1 SQLite commit
    from trading_logger import TradingLogger
    db_file = tmp_path / "test_signals.db"
    tl = TradingLogger(db_path=str(db_file))
    items = [
        {"code": f"60000{i}", "resample": "d", "name": f"股{i}", "rules": "[]", "last_alert": 0,
         "tags": "auto", "rule_type_tag": "", "create_price": 10.0 + i, "created_time": "2026-11-19 09:30:00"}
        for i in range(5)
    ]
    assert tl.log_voice_alert_configs_batch(items) is True
    with sqlite3.connect(str(db_file)) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM voice_alerts").fetchone()[0]
    assert cnt == 5


def test_ramdisk_winerror1_safe_resolve_and_fusion_quit_guard(tmp_path, monkeypatch):
    import datetime
    import json
    from pathlib import Path
    from ats import storage_archive
    from ats.fusion import paper_follow
    from ats.ui.fusion_ladder_dialog import FusionLadderDialog

    # 1. Path.resolve() raising OSError WinError 1 on RAMDisk must not fail archive cleanup or paper_follow
    parts_dir = tmp_path / "reconciliation_20261101.jsonl.parts"
    parts_dir.mkdir()
    seg = parts_dir / "seg_0001.jsonl.gz"
    seg.write_bytes(b"test")
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "paper_account_state.json").write_text(
        json.dumps({"positions": {}, "orders": []}), encoding="utf-8"
    )

    def _raise_winerror1(self, strict=False):
        raise OSError(1, "Incorrect function (WinError 1 simulated RAMDisk)")

    monkeypatch.setattr(Path, "resolve", _raise_winerror1)
    removed = storage_archive.remove_expired_reconciliation_segments(
        tmp_path, retention_days=7, today=datetime.date(2026, 11, 19)
    )
    assert "reconciliation_20261101.jsonl.parts\\seg_0001.jsonl.gz" in [
        r.replace("/", "\\") for r in removed
    ]
    res = paper_follow.read_paper_account(tmp_path)
    assert res["read_status"] == "READY"
    assert str(res["source_path"]).endswith("paper_account_state.json")

    # 2. FusionLadderDialog quit cleanup tolerates deleted C++ worker / dialog objects
    class _DeletedWorker:
        def isRunning(self):
            raise RuntimeError("wrapped C/C++ object of type QThread has been deleted")

    class _FakeDlg:
        _calendar_worker = _DeletedWorker()
        _worker = None
        _follow_worker = None
        _active_fusion_workers = FusionLadderDialog._active_fusion_workers

    fake_dlg = _FakeDlg()
    assert fake_dlg._active_fusion_workers() == []
    FusionLadderDialog._wait_fusion_workers_on_quit(fake_dlg)
    assert fake_dlg._is_closing is True


@pytest.mark.parametrize("interval", [60, 300, 900])
def test_review_configured_snapshot_interval_and_failed_save_retry(tmp_path, interval):
    from contextlib import nullcontext
    from unittest.mock import MagicMock
    clock = {"now": 1000.0 + interval - 1}
    save = _extract_method(
        "realtime_data_service.py", "DataPublisher", "save_cache",
        time=SimpleNamespace(time=lambda: clock["now"]),
        datetime=SimpleNamespace(now=lambda: SimpleNamespace(strftime=lambda _: "1000")),
        timed_ctx=lambda *a, **kw: nullcontext(),
    )
    cache = MagicMock()
    cache.__len__.return_value = 1001
    cache._is_dirty = True
    cache.save_cache.side_effect = [False, True]
    owner = SimpleNamespace(_save_lock=threading.Lock(), kline_cache=cache,
                            _save_interval=interval, _last_save_ts=1000.0,
                            _is_recovered_empty=False, _stop_event=threading.Event(),
                            _cache_path=str(tmp_path / "synthetic.pkl"), cache_slot=None)
    save(owner)
    cache.save_cache.assert_not_called()
    clock["now"] = 1000.0 + interval + 1
    save(owner)
    assert owner._last_save_status == "FAILED"
    assert owner._last_save_ts == 1000.0
    save(owner)
    assert owner._last_save_status == "SUCCESS"
    assert owner._last_save_ts == clock["now"]
    assert cache.save_cache.call_count == 2
    cache.save_cache.assert_called_with(owner._cache_path, lock_timeout=0.5)


def test_review_identical_tick_reuses_stats_and_maps_but_changed_tick_invalidates():
    from realtime_data_service import MinuteKlineCache
    kc = MinuteKlineCache(max_len=2)
    start = datetime.datetime.now().replace(hour=10, minute=0, second=0, microsecond=0).timestamp()
    rows = [dict(code="000001", time=start + offset, open=10., high=10., low=10.,
                 close=10., volume=100., cum_vol_start=0.) for offset in (0, 60)]
    kc.from_dataframe(pd.DataFrame(rows))
    first = kc._get_daily_stats("000001")
    version = kc._daily_stats_version
    sentinel = {"000001": {"nclose": 10.}}
    kc._cached_twap_maps_dict = sentinel
    kc._update_internal("000001", 10., 100., int(start + 60), hhmm=1001)
    assert kc._get_daily_stats("000001") is first
    assert kc._daily_stats_version == version
    assert kc._cached_twap_maps_dict is sentinel
    kc._update_internal("000001", 20., 100., int(start + 60), hhmm=1001)
    assert kc._get_daily_stats("000001") is not first
    assert kc._daily_stats_version > version
    assert kc._cached_twap_maps_dict is None


def _transport_test_state(count=64):
    from ats.fusion.hot_pool import HotPoolState
    state = HotPoolState()
    state.current_trade_date = "2026-11-18"
    state.last_valid_ts = 100.0
    state.observation_history = {
        f"{i:06d}": [dict(trade_date=f"2026-11-{day:02d}", last_ts=100,
                          strength={f"value_{j}": j * .25 for j in range(20)},
                          signals={"gradient": {"last_ts": 100}}, supported_buckets=[1, 2])
                     for day in range(11, 19)] for i in range(count)
    }
    return state


def test_next_snapshot_delta_roundtrip_changes_deletes_and_worker_restart(tmp_path):
    from ats import snapshot_codec as codec
    from ats.fusion import hot_pool as hp
    state = _transport_test_state()
    client = codec.CodecClient()
    try:
        frame, kind, _ = codec.freeze_state_parts(state)
        first = client.request(frame, kind, str(tmp_path), True)
        assert first["success"] and first["history_blocks_sent"] == 64
        with state._state_lock:
            state.last_valid_ts += 1
            state.observation_history["000001"][-1]["signals"]["gradient"]["last_ts"] = 110
            state.observation_history["000001"][-1]["strength"]["ratio"] = float("nan")
            del state.observation_history["000002"]
        frame, kind, _ = codec.freeze_state_parts(state)
        second = client.request(frame, kind, str(tmp_path), True)
        assert second["success"] and second["history_blocks_sent"] == 1
        assert second["wire_bytes"] < first["wire_bytes"] / 5
        loaded = hp.load_hot_pool_state("2026-11-18", str(tmp_path))
        assert "000002" not in loaded.observation_history
        assert loaded.observation_history["000001"][-1]["signals"]["gradient"]["last_ts"] == 110
        import math
        assert math.isnan(loaded.observation_history["000001"][-1]["strength"]["ratio"])
        # This process belongs to this test, never a production PID.
        old_pid = client.process.pid
        client.close()
        state.last_valid_ts += 1
        frame, kind, _ = codec.freeze_state_parts(state)
        third = client.request(frame, kind, str(tmp_path), True)
        assert third["success"] and third["worker_pid"] != old_pid
        assert third["history_blocks_sent"] == 63
    finally:
        client.close()


def test_next_snapshot_cache_miss_retries_same_detached_frame(tmp_path):
    from ats import snapshot_codec as codec
    from ats.fusion import hot_pool as hp
    state = _transport_test_state(4)
    client = codec.CodecClient()
    try:
        frame, kind, _ = codec.freeze_state_parts(state)
        assert client.request(frame, kind, str(tmp_path), True)["success"]
        state.last_valid_ts = 110
        state.observation_history["999999"] = [{"trade_date": "2026-11-18", "score": 85}]
        frozen, kind, _ = codec.freeze_state_parts(state)
        # Simulate a lost receiver baseline without losing pipe framing.
        client._known_history["999999"] = frozen.history["999999"].digest
        state.last_valid_ts = 120
        state.observation_history["999999"][0]["score"] = 5
        result = client.request(frozen, kind, str(tmp_path), True)
        assert result["success"] and result["history_blocks_sent"] == 5
        loaded = hp.load_hot_pool_state("2026-11-18", str(tmp_path))
        assert loaded.last_valid_ts == 110
        assert loaded.observation_history["999999"][0]["score"] == 85
    finally:
        client.close()


def test_next_snapshot_bounded_immutable_cache_and_corrupt_block(monkeypatch):
    from collections import OrderedDict
    from ats import snapshot_codec as codec
    state = _transport_test_state(8)
    frame, kind, _ = codec.freeze_state_parts(state)
    monkeypatch.setattr(codec, "_HISTORY_CACHE_BYTES", 5000)
    cache = OrderedDict()
    blocks, _ = frame.transport({})
    wire = b"".join(blocks)
    data, digest = codec._decode_history_frame(wire, cache)
    assert digest == frame.content_digest
    assert sum(len(row.data) for row in cache.values()) <= 5000
    assert len(data["observation_history"]) == 8
    assert all(isinstance(row.data, bytes) for row in cache.values())
    assert {code: codec.marshal.loads(row.data) for code, row in data["observation_history"].items()} == state.observation_history
    known = {code: row.digest for code, row in cache.items()}
    blocks, changed = frame.transport(known)
    assert changed > 0
    assert codec._decode_history_frame(b"".join(blocks), cache)[0] is not None
    corrupt = bytearray(wire)
    corrupt[-1] ^= 1
    with pytest.raises(ValueError, match="digest mismatch"):
        codec._decode_history_frame(bytes(corrupt), OrderedDict())


def test_next_chunk_freeze_retries_mutation_and_preserves_legacy_fallback(monkeypatch):
    from ats import snapshot_codec as codec
    state = _transport_test_state(2)
    original = state._snapshot_dict
    calls = []

    def mutate_once():
        if not calls:
            calls.append(True)
            with state._state_lock:
                state.last_valid_ts = 110
                state.observation_history["000000"][-1]["last_ts"] = 110
        return original()

    monkeypatch.setattr(state, "_snapshot_dict", mutate_once)
    frame, kind, metrics = codec.freeze_state_parts(state)
    assert metrics["retries"] == 1
    assert codec.thaw(frame, kind)["last_valid_ts"] == 110
    state._state_lock = threading.RLock()
    frame, kind, _ = codec.freeze_state_parts(state)
    assert kind == "pickle" and codec.thaw(frame, kind)["last_valid_ts"] == 110


@lru_cache(maxsize=1)
def _before_component_cache_evaluator():
    import subprocess
    import bidding_momentum_detector as module
    source = subprocess.run(["git", "show", "9c403a66:stock_standalone/bidding_momentum_detector.py"],
                            check=True, capture_output=True, text=True, encoding="utf-8").stdout
    fn = next(n for n in ast.walk(ast.parse(source))
              if isinstance(n, ast.FunctionDef) and n.name == "_evaluate_code_unlocked")
    ns = dict(vars(module))
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "before_component_cache", "exec"), ns)
    return ns[fn.name]


def _score_equivalence_owner():
    from bidding_momentum_detector import BiddingMomentumDetector, TickSeries
    owner = BiddingMomentumDetector.__new__(BiddingMomentumDetector)
    owner._lock = threading.RLock()
    owner.realtime_service = None
    owner.stock_selector_seeds = {}
    owner.simulation_mode = True
    owner.in_history_mode = False
    owner.last_market_avg = -1.0
    owner.strategies = dict(new_high={"enabled": True}, amplitude={"enabled": True, "min": 0, "max": 20},
                            pct_change={"enabled": True, "min": 1.5, "max": 9.5},
                            ma_rebound={"enabled": True}, surge_vol={"enabled": True, "min_ratio": 1.5},
                            consecutive_up={"enabled": True, "bars": 2})
    now = datetime.datetime.now().replace(hour=10, minute=0, second=0, microsecond=0).timestamp()
    owner.last_data_ts = now
    owner._today_anchor_930 = now - 1800
    tick = TickSeries("000001")
    tick.last_close = 10.0
    tick.last_high = 10.4
    tick.open_price = 10.0
    tick.now_price = 10.2
    tick.ma20, tick.ma60 = 10.0, 9.9
    tick.total_vol, tick.vol_ratio = 100000., 1.5
    for i in range(6):
        tick.push_kline(dict(time=now - (5-i)*60, close=10.1 + i*.02,
                            open=10., low=10., high=10.3, volume=1000.+i*100))
    owner._tick_series = {"000001": tick}
    return owner


@pytest.mark.parametrize("change", ["none", "price", "bars", "strategy", "seed", "market", "baseline", "uncacheable"])
def test_next_component_reuse_preserves_every_state_transition(monkeypatch, change):
    import copy
    import bidding_momentum_detector as module
    before, after = _score_equivalence_owner(), _score_equivalence_owner()
    monkeypatch.setattr(module.time, "time", lambda: 10000.0)
    original = _before_component_cache_evaluator()
    for iteration in range(8):
        if iteration == 4:
            for owner in (before, after):
                tick = owner._tick_series["000001"]
                if change == "price": tick.now_price = 10.5
                elif change == "bars": tick.klines[-2]["close"] = 10.3
                elif change == "strategy": owner.strategies["consecutive_up"]["bars"] = 5
                elif change == "seed": owner.stock_selector_seeds["000001"] = {"reason": "new|seed"}
                elif change == "market": owner.last_market_avg = 0.5
                elif change == "baseline":
                    owner.realtime_service = SimpleNamespace(emotion_baseline=SimpleNamespace(
                        get_baseline=lambda _: 88., get_baseline_detail=lambda _: "连续3阳"))
                elif change == "uncacheable": owner.strategies["unused"] = lambda: None
        with before._lock:
            original(before, "000001")
        after._evaluate_code("000001")
        def business_state(owner):
            tick = owner._tick_series["000001"]
            return {name: copy.deepcopy(getattr(tick, name)) for name in tick.__slots__
                    if name != "_score_timestamp_cache"}
        assert business_state(after) == business_state(before)
        assert after.last_data_ts == before.last_data_ts
    assert after._tick_series["000001"].momentum_score > 0
    assert after._tick_series["000001"]._score_timestamp_cache is not None


def test_next_quote_time_cache_invalidates_when_timestamp_changes():
    owner = _score_equivalence_owner()
    for _ in range(4): owner._evaluate_code("000001")
    previous = owner._tick_series["000001"]._score_timestamp_cache
    owner._tick_series["000001"].klines[-1]["time"] += 60
    owner._evaluate_code("000001")
    current = owner._tick_series["000001"]._score_timestamp_cache
    assert current is not previous and current[2] == previous[2] + 60


@pytest.mark.parametrize("raw_kind", ["numeric", "iso", "stale", "invalid"])
def test_next_cached_quote_parse_keeps_freshness_and_fallback_clocks(monkeypatch, raw_kind):
    import copy
    import bidding_momentum_detector as module
    before, after = _score_equivalence_owner(), _score_equivalence_owner()
    original = _before_component_cache_evaluator()
    now = before.last_data_ts
    raw = (now - 86400 if raw_kind == "stale" else
           datetime.datetime.fromtimestamp(now).isoformat() if raw_kind == "iso" else
           "invalid" if raw_kind == "invalid" else now)
    for owner in (before, after):
        owner.simulation_mode = False
        owner.last_data_ts = 0
        owner._tick_series["000001"].klines[-1]["time"] = raw
    for i in range(4):
        monkeypatch.setattr(module.time, "time", lambda i=i: now + i * 60)
        original(before, "000001")
        after._evaluate_code("000001")
        left, right = before._tick_series["000001"], after._tick_series["000001"]
        assert {field: copy.deepcopy(getattr(left, field)) for field in left.__slots__
                if field != "_score_timestamp_cache"} == {
                    field: copy.deepcopy(getattr(right, field)) for field in right.__slots__
                    if field != "_score_timestamp_cache"}
        assert after.last_data_ts == before.last_data_ts


@pytest.mark.parametrize("same_process", [False, True])
def test_next_external_snapshot_filters_closed_hidden_and_same_process_windows(monkeypatch, same_process):
    class User32:
        def FindWindowW(self, _parent, title):
            return 101 if "ATS" in title else 202 if "多周期" in title else 303

        def GetWindowThreadProcessId(self, hwnd, out):
            out._obj.value = 123 if same_process else 456

        def IsWindow(self, hwnd): return hwnd != 12
        def IsWindowVisible(self, hwnd): return hwnd != 303

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=User32()))
    scan = _extract_method("instock_MonitorTK.py", "StockMonitorApp", "_scan_rotator_external_windows",
                           os=SimpleNamespace(getpid=lambda: 123))
    base = dict(visualizer=11, stock_monitor=12, fusion_ladder=13, ipo_detector=14)
    result = scan(SimpleNamespace(), base)
    assert result["ats_terminal"] == 101
    assert result["multi_period"] == (0 if same_process else 202)
    assert result["stock_monitor"] == result["sector_rotation"] == 0
    assert base["stock_monitor"] == 12


def _refresh_pool_harness():
    tree = _source_tree("instock_MonitorTK.py")
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "StockMonitorApp")
    init = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    assignments = [n for n in ast.walk(init) if isinstance(n, ast.Assign) and
                   (any(isinstance(t, ast.Name) and t.id == "_strategy_workers" for t in n.targets)
                    or isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
                    and n.value.func.id == "ThreadPoolExecutor")]
    assignments.sort(key=lambda n: n.lineno)
    # A real, not-yet-initialized Tk reproduces its missing-attribute delegation.
    owner = tk.Tk.__new__(tk.Tk)
    ns = dict(self=owner, cct=SimpleNamespace(livestrategy_max_workers=4), ThreadPoolExecutor=ThreadPoolExecutor)
    exec(compile(ast.Module(body=assignments, type_ignores=[]), "refresh_pool_harness", "exec"), ns)
    return owner


@pytest.mark.parametrize("workers", [1, 4, 8])
def test_startup_real_tk_prefix_before_interpreter_creation(monkeypatch, workers):
    import sys
    init = next(n for n in ast.walk(_source_tree("instock_MonitorTK.py"))
                if isinstance(n, ast.ClassDef) and n.name == "StockMonitorApp")
    init = next(n for n in init.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    prefix = []
    for statement in init.body:
        if (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                and ast.unparse(statement.value.func) == "super().__init__"):
            break
        prefix.append(statement)
    assert len(prefix) < len(init.body)
    function = ast.FunctionDef(name="preinit", args=init.args, body=prefix,
                               decorator_list=[], returns=None)
    monkeypatch.setitem(sys.modules, "dpi_utils", SimpleNamespace(set_process_dpi_awareness=Mock()))
    owner = tk.Tk.__new__(tk.Tk)
    ns = dict(sys=SimpleNamespace(platform="isolated"), time=time, threading=threading,
              cct=SimpleNamespace(livestrategy_max_workers=workers), logger=Mock(),
              ThreadPoolExecutor=ThreadPoolExecutor)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])),
                 "tk_real_preinit", "exec"), ns)
    try:
        ns["preinit"](owner)
        assert "tk" not in vars(owner), "test must exercise the pre-interpreter startup phase"
        assert ns["_global_app_instance"] is owner
        assert owner.executor._max_workers == min(4, workers)
        assert owner.compute_executor.submit(lambda: "ready").result(timeout=2) == "ready"
    finally:
        for value in vars(owner).values():
            if isinstance(value, ThreadPoolExecutor):
                value.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("initialized, broken_handle", [(False, False), (True, False), (True, True)])
def test_startup_emergency_cleanup_handles_partial_tk_and_remains_idempotent(initialized, broken_handle):
    owner = tk.Tk.__new__(tk.Tk)
    precise, orphan = Mock(), Mock()
    precise.is_alive.side_effect = RuntimeError("closed process handle") if broken_handle else None
    precise.is_alive.return_value = True
    orphan.is_alive.return_value = True
    if initialized:
        owner.proc = precise
    node = next(n for n in _source_tree("instock_MonitorTK.py").body
                if isinstance(n, ast.FunctionDef) and n.name == "emergency_cleanup_subprocesses")
    ns = dict(_global_app_instance=owner, _emergency_cleanup_started=False,
              _emergency_cleanup_lock=threading.Lock(),
              mp=SimpleNamespace(current_process=lambda: SimpleNamespace(name="MainProcess"),
                                 active_children=Mock(return_value=[orphan])),
              time=SimpleNamespace(sleep=Mock()))
    exec(compile(ast.Module(body=[node], type_ignores=[]), "tk_emergency_cleanup", "exec"), ns)
    cleanup = ns["emergency_cleanup_subprocesses"]
    cleanup()
    cleanup()
    assert "tk" not in vars(owner)
    assert ns["_emergency_cleanup_started"] is True
    ns["mp"].active_children.assert_called_once()
    orphan.terminate.assert_called_once()
    orphan.join.assert_called_once()
    orphan.kill.assert_called_once()
    if initialized and not broken_handle:
        precise.terminate.assert_called_once()
        precise.join.assert_called_once()
        precise.kill.assert_called_once()


def test_next_background_queue_cannot_starve_refresh_and_is_closed():
    owner = _refresh_pool_harness()
    release, both_started = threading.Event(), threading.Event()
    count, gate = [], threading.Lock()

    def slow_work():
        with gate:
            count.append(True)
            if len(count) == 2: both_started.set()
        release.wait(5)

    try:
        tasks = [owner.background_executor.submit(slow_work) for _ in range(2)]
        assert both_started.wait(2)
        assert owner.compute_executor.submit(lambda: "refresh").result(timeout=2) == "refresh"
        assert all(not f.done() for f in tasks)
        queued = owner.background_executor.submit(lambda: "cancelled")
        loop = next(n for n in ast.walk(_source_tree("instock_MonitorTK.py")) if isinstance(n, ast.For)
                    and isinstance(n.target, ast.Name) and n.target.id == "pool_name"
                    and any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                            and c.func.attr == "shutdown" for c in ast.walk(n)))
        exec(compile(ast.Module(body=[loop], type_ignores=[]), "shutdown_pools", "exec"),
             dict(self=owner, logger=Mock()))
        assert queued.cancelled()
        with pytest.raises(RuntimeError): owner.background_executor.submit(lambda: None)
    finally:
        release.set()
        for value in vars(owner).values():
            if isinstance(value, ThreadPoolExecutor): value.shutdown(wait=True, cancel_futures=True)


def test_next_compute_queue_only_receives_refresh_pipeline():
    calls = [n for n in ast.walk(_source_tree("instock_MonitorTK.py")) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and ast.unparse(n.func) == "self.compute_executor.submit"]
    assert len(calls) == 1
    assert ast.unparse(calls[0].args[0]) == "self._run_compute_async"


@pytest.mark.parametrize("close_during_scan", [False, True])
def test_next_external_discovery_is_singleflight_and_never_waits_on_ui(close_during_scan):
    entered, release = threading.Event(), threading.Event()
    ids = []
    owner = SimpleNamespace(_win_cache={}, _win_scan_requested_t=-100., _is_closing=False)

    def scan(force=False):
        ids.append(threading.get_ident())
        entered.set()
        assert release.wait(5)
        return dict(visualizer=11, stock_monitor=12, fusion_ladder=13, ipo_detector=14)

    owner._scan_external_windows = scan
    owner._scan_rotator_external_windows = lambda base: dict(base, ats_terminal=101)
    cached = _extract_method("instock_MonitorTK.py", "StockMonitorApp", "_scan_windows_cached")
    started = time.monotonic()
    assert cached(owner, force=True) == {}
    assert entered.wait(2)
    assert cached(owner, force=True) == {}
    assert time.monotonic() - started < 1.0
    assert len(ids) == 1 and ids[0] != threading.get_ident()
    owner._is_closing = close_during_scan
    release.set()
    assert owner._win_scan_gate.acquire(timeout=5)
    owner._win_scan_gate.release()
    if close_during_scan:
        assert owner._win_cache == {}
    else:
        assert owner._rotator_external_windows["ats_terminal"] == 101
        assert owner._rotator_external_revision == 1


def test_next_rotator_ui_uses_validated_cache_and_preserves_mru(monkeypatch):
    import sys
    import types
    calls = []

    class User32:
        def GetForegroundWindow(self):
            calls.append("foreground")
            return 202

        def __getattr__(self, name):
            def forbidden(*args):
                calls.append(name)
                raise AssertionError("foreign window enumeration on UI")
            return forbidden

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=User32()))
    fake_ladder = types.ModuleType("ats.ui.fusion_ladder_dialog")
    fake_ladder.get_open_fusion_ladder_dialog = lambda: None
    monkeypatch.setitem(sys.modules, fake_ladder.__name__, fake_ladder)
    owner = SimpleNamespace(winfo_exists=lambda: False, _window_mru_list=[303, 101],
                            _scan_windows_cached=lambda: {}, _rotator_external_windows=dict(
                                ats_terminal=101, multi_period=202, sector_rotation=303,
                                ipo_detector=14, visualizer=11, stock_monitor=12, fusion_ladder=13))
    collect = _extract_method("instock_MonitorTK.py", "StockMonitorApp", "_get_all_open_trade_windows",
                              os=os, is_qt_win_alive=lambda _: False)
    windows = collect(owner)
    assert set(windows) == {101, 202, 303, 11, 12, 13, 14}
    assert windows[0] == 202 and windows.index(303) < windows.index(101)
    assert set(calls) == {"foreground"}
    assert owner._rotator_window_names[101].endswith("(ATSTerminal)")


def test_next_scoreloop_and_callback_share_one_tick_transaction():
    from bidding_momentum_detector import BiddingMomentumDetector
    owner = BiddingMomentumDetector.__new__(BiddingMomentumDetector)
    owner._lock = threading.RLock()
    owner._score_active = True
    owner._score_index, owner._score_chunk_size = 0, 1
    owner._score_codes, owner._score_anchor_930 = ["000001"], 0
    owner._sector_dirty_codes = set()
    entered, release, pushed = threading.Event(), threading.Event(), threading.Event()
    owner._tick_series = {"000001": SimpleNamespace(push_kline=lambda _: pushed.set())}
    owned = []

    def evaluate(*args, **kwargs):
        owned.append(owner._lock._is_owned())
        entered.set()
        assert release.wait(5)

    owner._evaluate_code_unlocked = evaluate
    loop = threading.Thread(target=owner._score_step_inner)
    callback = threading.Thread(target=owner._on_tick, args=("000001", {"close": 10.}))
    try:
        loop.start()
        assert entered.wait(2)
        callback.start()
        assert not pushed.wait(.05)
    finally:
        release.set()
        loop.join(3)
        if callback.ident is not None: callback.join(3)
    assert pushed.is_set() and owned == [True, True]
    assert not loop.is_alive() and not callback.is_alive()


def test_next_quote_time_cache_respects_timezone_context(monkeypatch):
    import bidding_momentum_detector as module
    owner = _score_equivalence_owner()
    owner._evaluate_code("000001")
    tick = owner._tick_series["000001"]
    previous = tick._score_timestamp_cache
    owner._evaluate_code("000001")
    assert tick._score_timestamp_cache is previous
    monkeypatch.setattr(module.time, "tzname", ("test-standard", "test-daylight"))
    owner._evaluate_code("000001")
    assert tick._score_timestamp_cache is not previous
    assert tick._score_timestamp_cache[2] == previous[2]


def test_next_history_transport_keeps_trade_days_separate(tmp_path):
    from ats import snapshot_codec as codec
    from ats.fusion import hot_pool as hp
    state = _transport_test_state(2)
    client = codec.CodecClient()
    try:
        frame, kind, _ = codec.freeze_state_parts(state)
        assert client.request(frame, kind, str(tmp_path), True)["success"]
        with state._state_lock:
            state.current_trade_date = "2026-11-19"
            state.last_valid_ts += 1
        frame, kind, _ = codec.freeze_state_parts(state)
        result = client.request(frame, kind, str(tmp_path), True)
        assert result["success"] and result["history_blocks_sent"] == 0
        old = hp.load_hot_pool_state("2026-11-18", str(tmp_path))
        new = hp.load_hot_pool_state("2026-11-19", str(tmp_path))
        assert old.current_trade_date == "2026-11-18" and old.last_valid_ts == 100
        assert new.current_trade_date == "2026-11-19" and new.last_valid_ts == 101
        assert new.observation_history == old.observation_history
    finally:
        client.close()


@lru_cache(maxsize=1)
def _gap_legacy_counter():
    import subprocess
    from typing import Optional
    source = subprocess.run(["git", "show", "4e1666ca:stock_standalone/realtime_data_service.py"],
                            check=True, capture_output=True, encoding="utf-8").stdout
    cls = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == "MinuteKlineCache")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "count_gaps")
    ns = dict(Optional=Optional)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "legacy_gap_counter", "exec"), ns)
    return ns["count_gaps"]


def _gap_fixture(monkeypatch):
    import global_favorites
    import trading_kernel.kernel_service as kernel
    from realtime_data_service import MinuteKlineCache
    from trading_kernel.execution.paper_adapter import PaperExecutionAdapter
    from trading_kernel.execution.confirm_adapter import ConfirmExecutionAdapter
    cache = MinuteKlineCache(max_len=200)
    cache._shared_cache = {f"{i:06d}": [None] * n for i, n in [(1, 3), (2, 1), (3, 0), (4, 200), (5, 1), (6, 1), (7, 1)]}
    cache._v_reversal_pool = {"000002"}
    cache._consolidation_flags = {"000003": {"phase": "WATCH"}, "000010": {"phase": "INIT"}}
    cache._supplemented_codes = {"000004", "000009"}
    favorites = {"000001", "000008"}
    favorite_getter = Mock(side_effect=lambda: set(favorites))
    monkeypatch.setattr(global_favorites, "GlobalFavoriteManager", lambda: SimpleNamespace(get_favorite_stocks=favorite_getter))
    paper = PaperExecutionAdapter.__new__(PaperExecutionAdapter)
    paper.account = SimpleNamespace(positions={"000005": SimpleNamespace(to_dict=lambda: dict(
        volume=100., entry_price=10., entry_time="2026-11-18T09:30:00"))})
    paper.orders = [dict(code="000005", action="BUY", volume=100., price=10., timestamp="2026-11-18T09:30:00")]
    confirm = ConfirmExecutionAdapter.__new__(ConfirmExecutionAdapter)
    confirm.underlying_adapter = paper
    broker = SimpleNamespace(get_positions=Mock(return_value={"000006": {}, "000011": {}}))
    service = SimpleNamespace(paper_adapter=paper, confirm_adapter=confirm, broker_adapter=broker)
    factory = Mock(return_value=service)
    monkeypatch.setattr(kernel, "get_kernel_service", factory)
    return SimpleNamespace(cache=cache, favorites=favorites, favorite_getter=favorite_getter,
                           paper=paper, confirm=confirm, broker=broker, service=service, factory=factory)


@pytest.mark.parametrize("threshold", [-1, 0, 2, 3, 200])
@pytest.mark.parametrize("requested", [None, set(), {"000003", "000008", "000009", "000010", "000011", "000012"}])
def test_gap_batch_matches_legacy_sources_and_missing_empty_rules(monkeypatch, threshold, requested):
    fixture = _gap_fixture(monkeypatch)
    fixture.cache._publisher = SimpleNamespace(racing_detector=SimpleNamespace(stock_selector_seeds={"000012": {}}))
    expected = _gap_legacy_counter()(fixture.cache, threshold, requested)
    assert fixture.cache.count_gaps(threshold, requested) == expected


def test_gap_batch_rebuilds_t1_once_without_kline_lock(monkeypatch):
    import trading_kernel.t1_position_facts as facts
    fixture = _gap_fixture(monkeypatch)
    original = facts.build_t1_position_facts
    held = []

    def build(*args, **kwargs):
        held.append(fixture.cache._lock._is_owned())
        return original(*args, **kwargs)

    monkeypatch.setattr(facts, "build_t1_position_facts", build)
    fixture.cache._shared_cache.update({f"{i:06d}": [None] for i in range(100, 1100)})
    result = fixture.cache.count_gaps(active_codes=set(fixture.cache._shared_cache))
    assert held == [False]
    fixture.favorite_getter.assert_called_once()
    fixture.factory.assert_called_once()
    fixture.broker.get_positions.assert_called_once()
    assert "000005" in result and "000006" in result


def test_gap_slow_provider_allows_writer_and_returns_one_cache_snapshot(monkeypatch):
    fixture = _gap_fixture(monkeypatch)
    entered, release, written = threading.Event(), threading.Event(), threading.Event()
    fixture.cache._shared_cache = {"000005": []}
    lock_states, results, failures = [], [], []

    def slow_positions():
        lock_states.append(fixture.cache._lock._is_owned())
        entered.set()
        assert release.wait(4)
        return {"000005": {}}

    fixture.paper.get_positions = slow_positions

    def scan():
        try: results.append(fixture.cache.count_gaps(threshold=2))
        except Exception as exc: failures.append(exc)

    def write():
        with fixture.cache._lock:
            fixture.cache._shared_cache["000005"] = [None] * 3
            fixture.cache._shared_cache["000007"] = []
            fixture.cache._v_reversal_pool.add("000007")
        written.set()

    scanner, writer = threading.Thread(target=scan), threading.Thread(target=write)
    try:
        scanner.start()
        assert entered.wait(2)
        writer.start()
        assert written.wait(1), "provider lookup still blocks the K-line writer"
    finally:
        release.set()
        scanner.join(5)
        if writer.ident is not None: writer.join(5)
    assert not failures and results == [{"000005": 0}] and lock_states == [False]
    assert fixture.cache.count_gaps(threshold=2) == {"000007": 0}
    assert not scanner.is_alive() and not writer.is_alive()


def test_gap_membership_is_fresh_after_holdings_favorites_and_restore_changes(monkeypatch):
    fixture = _gap_fixture(monkeypatch)
    first = fixture.cache.count_gaps(active_codes={"000008"})
    assert "000005" in first and "000008" in first
    fixture.paper.account.positions.clear()
    fixture.favorites.clear()
    fixture.cache._v_reversal_pool.clear()
    fixture.cache._consolidation_flags.clear()
    fixture.cache._supplemented_codes.clear()
    fixture.broker.get_positions.return_value = {"000007": {}}
    assert fixture.cache.count_gaps(active_codes={"000008"}) == {"000007": 1}
    fixture.cache.from_dict({"000007": []}, merge=False)
    assert fixture.cache.count_gaps(active_codes={"000007"}) == {"000007": 0}
    fixture.broker.get_positions.return_value = {}
    assert fixture.cache.count_gaps(active_codes={"000007"}) == {}


@pytest.mark.parametrize("stage", ["favorite", "paper", "confirm", "broker"])
def test_gap_provider_failures_keep_legacy_source_precedence(monkeypatch, stage):
    fixture = _gap_fixture(monkeypatch)
    failure = RuntimeError("isolated provider failure")
    if stage == "favorite": fixture.favorite_getter.side_effect = failure
    elif stage == "paper": fixture.paper.get_positions = Mock(side_effect=failure)
    elif stage == "confirm": fixture.confirm.get_positions = Mock(side_effect=failure)
    else: fixture.broker.get_positions.side_effect = failure
    requested = {"000008", "000009", "000011"}
    expected = _gap_legacy_counter()(fixture.cache, 200, requested)
    assert fixture.cache.count_gaps(200, requested) == expected


def test_gap_custom_confirm_getter_is_not_bypassed(monkeypatch):
    fixture = _gap_fixture(monkeypatch)
    fixture.confirm.get_positions = Mock(return_value={"000007": {}})
    assert "000007" in fixture.cache.count_gaps()
    fixture.confirm.get_positions.assert_called_once()


@pytest.mark.parametrize("empty", [False, True])
def test_gap_local_admission_never_initializes_unused_kernel(monkeypatch, empty):
    fixture = _gap_fixture(monkeypatch)
    fixture.cache._shared_cache = {} if empty else {"000002": []}
    assert fixture.cache.count_gaps() == ({} if empty else {"000002": 0})
    fixture.factory.assert_not_called()
    fixture.favorite_getter.assert_not_called()


def test_gap_custom_admission_predicate_keeps_order_and_runs_without_lock(monkeypatch):
    fixture = _gap_fixture(monkeypatch)
    called = []

    def custom(code, publisher=None):
        called.append((code, fixture.cache._lock._is_owned()))
        return code == "000007"

    fixture.cache.is_active_stock = custom
    assert fixture.cache.count_gaps(active_codes={"000007", "000008"}) == {"000007": 1}
    assert [code for code, _ in called[:7]] == list(fixture.cache._shared_cache)
    assert not any(owned for _, owned in called)
    fixture.factory.assert_not_called()


def test_gap_fresh_trade_day_facts_and_recovery_gate_are_unchanged(monkeypatch):
    import trading_kernel.t1_position_facts as facts
    fixture = _gap_fixture(monkeypatch)
    fixture.paper._execution_block_reason = "RESTORE_RECONCILIATION_FAILED"
    day = [datetime.date(2026, 11, 18)]
    monkeypatch.setattr(facts, "date", SimpleNamespace(today=lambda: day[0]))
    outputs = []
    for today in (datetime.date(2026, 11, 18), datetime.date(2026, 11, 19)):
        day[0] = today
        fixture.cache.count_gaps()
        position = fixture.paper.get_positions()["000005"]
        outputs.append((position["sellable_qty"], position["today_buy_qty"]))
        assert fixture.paper._execution_block_reason == "RESTORE_RECONCILIATION_FAILED"
    assert outputs == [(0., 100.), (100., 0.)]


def test_gap_distinct_confirm_account_is_not_coalesced_with_paper(monkeypatch):
    fixture = _gap_fixture(monkeypatch)
    other = SimpleNamespace(get_positions=Mock(return_value={"000007": {}}))
    fixture.confirm.underlying_adapter = other
    result = fixture.cache.count_gaps()
    assert "000005" in result and "000007" in result
    other.get_positions.assert_called_once()


def test_gap_phase_keys_can_change_during_local_snapshot(monkeypatch):
    fixture = _gap_fixture(monkeypatch)
    entered, resume = threading.Event(), threading.Event()

    class Phase(dict):
        def get(self, key, default=None):
            entered.set()
            assert resume.wait(3)
            return super().get(key, default)

    fixture.cache._consolidation_flags = {"000007": Phase(phase="WATCH")}
    results, errors = [], []

    def scan():
        try: results.append(fixture.cache.count_gaps())
        except Exception as exc: errors.append(exc)

    thread = threading.Thread(target=scan)
    try:
        thread.start()
        assert entered.wait(2)
        # Wave-state discovery can publish new keys outside the K-line lock.
        fixture.cache._consolidation_flags["000013"] = {"phase": "WATCH"}
    finally:
        resume.set()
        thread.join(4)
    assert not errors and len(results) == 1 and "000007" in results[0]
    assert not thread.is_alive()



@pytest.fixture
def gap_publisher(monkeypatch, tmp_path):
    import realtime_data_service as rds

    pub = rds.DataPublisher.__new__(rds.DataPublisher)
    pub.is_ready = True
    pub.update_count = 15
    pub.data_version = 0
    pub._last_backfill_date = ""
    pub._next_gap_check_ts = 0.0
    pub.backfilled_codes_today = set()
    pub.bad_gap_codes = set()
    pub._bad_gap_date = datetime.date.today()
    pub.bad_gap_codes_path = str(tmp_path / "bad_gap_codes.json")
    pub.kline_cache = rds.MinuteKlineCache(max_len=10)
    pub._stop_event = threading.Event()
    pub._batch_update_lock = threading.RLock()
    pub._gap_check_lock = threading.Lock()
    pub._gap_commit_lock = threading.Lock()
    pub._gap_retry_codes = set()
    pub._backfill_lock = threading.Lock()
    pub._pending_batch_lock = threading.Lock()
    pub._pending_batch_condition = threading.Condition(pub._pending_batch_lock)
    clock = [1000.0]
    monkeypatch.setattr(rds, "time", SimpleNamespace(time=lambda: clock[0]))
    pub._apply_batch = lambda frame: pub._schedule_gap_check(frame, clock[0])
    yield pub, clock
    pub._stop_event.set()
    if pub._gap_check_lock.acquire(timeout=3):
        pub._gap_check_lock.release()


def wait_for_gap_scan(pub):
    assert pub._gap_check_lock.acquire(timeout=3)
    pub._gap_check_lock.release()


def test_tk_slow_membership_does_not_hold_batch_lock(gap_publisher, monkeypatch):
    import global_favorites

    pub, _ = gap_publisher
    entered, release = threading.Event(), threading.Event()
    calls = []

    def favorites():
        calls.append(True)
        entered.set()
        assert release.wait(3)
        return {"000001"}

    monkeypatch.setattr(global_favorites, "GlobalFavoriteManager", lambda: SimpleNamespace(get_favorite_stocks=favorites))
    pub.recover_from_hdf5_by_codes = lambda _: pytest.fail("stopped scan started HDF5")
    frame = pd.DataFrame({"code": ["000001"]})
    pub.kline_cache._shared_cache["000001"] = range(8)
    pub.update_batch(frame)
    assert not calls
    pub._next_gap_check_ts = 0
    pub.kline_cache._shared_cache.clear()
    pub.update_batch(frame)
    try:
        assert entered.wait(2)
        fed = threading.Event()
        next_batch = threading.Thread(target=lambda: (pub.update_batch(frame), fed.set()))
        next_batch.start()
        assert fed.wait(2)
        next_batch.join(2)
        assert len(calls) == 1
        pub._stop_event.set()
    finally:
        release.set()
        wait_for_gap_scan(pub)
    assert pub.backfilled_codes_today == set()


def test_tk_backfill_retries_lock_and_unavailable_hdf_before_marking(gap_publisher):
    pub, clock = gap_publisher
    pub.kline_cache._v_reversal_pool.add("000001")
    frame = pd.DataFrame({"code": ["000001"]})
    reads = []

    def history(codes):
        reads.append(codes)
        frame = pd.DataFrame()
        if len(reads) == 1:
            frame.attrs["gap_recovery_unavailable"] = True
        return frame

    pub.recover_from_hdf5_by_codes = history
    with pub._backfill_lock:
        pub.update_batch(frame)
        wait_for_gap_scan(pub)
        assert not reads and not pub.backfilled_codes_today
    clock[0] += 60
    pub.update_batch(frame)
    wait_for_gap_scan(pub)
    assert reads == [["000001"]]
    assert not pub.bad_gap_codes and not pub.backfilled_codes_today
    clock[0] += 60
    # The transiently deferred code is absent from the new quote packet.
    pub.kline_cache._shared_cache["000002"] = range(8)
    pub.update_batch(pd.DataFrame({"code": ["000002"]}))
    wait_for_gap_scan(pub)
    assert reads == [["000001"], ["000001"]]
    assert pub.bad_gap_codes == pub.backfilled_codes_today == {"000001"}
    with open(pub.bad_gap_codes_path, encoding="utf-8") as stream:
        assert json.load(stream) == {"day": pub._bad_gap_date.isoformat(), "codes": ["000001"]}


def test_tk_backfill_merges_success_before_marking_complete(gap_publisher):
    pub, _ = gap_publisher
    pub.kline_cache._v_reversal_pool.add("000001")
    import numpy as np
    start = int(datetime.datetime.fromisoformat("2025-06-09T09:40:00+08:00").timestamp())
    frame = pd.DataFrame({"code": "000001", "time": start + np.arange(8) * 60,
                          "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
                          "volume": 100.0, "cum_vol_start": np.arange(8) * 100.0})
    pub.recover_from_hdf5_by_codes = lambda _: frame
    pub.update_batch(frame[["code"]])
    wait_for_gap_scan(pub)
    assert len(pub.kline_cache._shared_cache["000001"]) == 8
    assert pub.data_version == 1
    assert pub.backfilled_codes_today == {"000001"} and not pub.bad_gap_codes


def test_tk_gap_provider_failure_schedules_early_retry(gap_publisher, monkeypatch):
    import global_favorites
    import trading_kernel.kernel_service as kernel

    pub, clock = gap_publisher
    calls = []

    def favorites():
        calls.append(True)
        if len(calls) == 1:
            raise OSError("favorites busy")
        return {"000001"}

    monkeypatch.setattr(global_favorites, "GlobalFavoriteManager", lambda: SimpleNamespace(get_favorite_stocks=favorites))
    monkeypatch.setattr(kernel, "get_kernel_service", lambda: None)
    pub.recover_from_hdf5_by_codes = lambda _: pd.DataFrame()
    frame = pd.DataFrame({"code": ["000001"]})
    pub.update_batch(frame)
    wait_for_gap_scan(pub)
    assert pub._next_gap_check_ts == clock[0] + 60
    assert not pub.backfilled_codes_today
    assert pub._gap_retry_codes == {"000001"}
    clock[0] += 60
    pub.kline_cache._shared_cache["000002"] = range(8)
    pub.update_batch(pd.DataFrame({"code": ["000002"]}))
    wait_for_gap_scan(pub)
    assert pub.backfilled_codes_today == {"000001"}


def test_tk_short_history_is_retried_on_the_next_trading_day(gap_publisher, monkeypatch):
    import realtime_data_service as rds

    pub, clock = gap_publisher
    dates = [datetime.datetime(2025, 6, 9, 10)]

    class ClockDateTime(datetime.datetime):
        @classmethod
        def now(cls):
            return dates[0]

    monkeypatch.setattr(rds, "datetime", ClockDateTime)
    calls = []
    pub.kline_cache._v_reversal_pool.add("000001")
    pub.recover_from_hdf5_by_codes = lambda codes: calls.append(codes) or pd.DataFrame()
    frame = pd.DataFrame({"code": ["000001"]})

    pub.update_batch(frame)
    wait_for_gap_scan(pub)
    assert pub.bad_gap_codes == {"000001"}
    clock[0] += 901
    pub.update_batch(frame)
    wait_for_gap_scan(pub)
    assert calls == [["000001"]]

    dates[0] += datetime.timedelta(days=1)
    clock[0] += 901
    pub.update_batch(frame)
    wait_for_gap_scan(pub)
    assert calls == [["000001"], ["000001"]]
    assert pub._bad_gap_date == dates[0].date()


def test_tk_stop_during_blacklist_fsync_keeps_existing_snapshot(gap_publisher, monkeypatch):
    import realtime_data_service as rds

    pub, _ = gap_publisher
    pub.kline_cache._v_reversal_pool.add("000001")
    pub.recover_from_hdf5_by_codes = lambda _: pd.DataFrame()
    entered, release = threading.Event(), threading.Event()
    saves = []
    pub.save_cache = lambda force: saves.append(force)
    path = Path(pub.bad_gap_codes_path)
    path.write_text('["000099"]', encoding="utf-8")
    pub.bad_gap_codes.add("000099")

    def slow_sync(fd):
        entered.set()
        assert release.wait(3)
        os.fsync(fd)

    os_api = SimpleNamespace(**vars(os))
    os_api.fsync = slow_sync
    monkeypatch.setattr(rds, "os", os_api)
    try:
        pub.update_batch(pd.DataFrame({"code": ["000001"]}))
        assert entered.wait(2)
        pub.stop()
        assert saves == [True] and pub._stop_event.is_set()
    finally:
        release.set()
        wait_for_gap_scan(pub)
    assert pub.bad_gap_codes == {"000099"} and not pub.backfilled_codes_today
    assert json.loads(path.read_text(encoding="utf-8")) == ["000099"]
    assert list(path.parent.iterdir()) == [path]


def test_tk_stop_during_numpy_merge_prevents_late_kline_publish(gap_publisher, monkeypatch):
    import numpy as np
    import realtime_data_service as rds

    pub, _ = gap_publisher
    codes = ["000001", "000002"]
    pub.kline_cache._v_reversal_pool.update(codes)
    start = int(datetime.datetime.fromisoformat("2025-06-09T09:40:00+08:00").timestamp())
    frame = pd.DataFrame({"code": "000001", "time": start + np.arange(8) * 60,
                          "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
                          "volume": 100.0, "cum_vol_start": np.arange(8) * 100.0})
    frame = pd.concat([frame, frame.assign(code="000002")], ignore_index=True)
    pub.kline_cache.from_dataframe(frame.groupby("code").head(1))
    original = dict(pub.kline_cache._shared_cache)
    pub.recover_from_hdf5_by_codes = lambda _: frame
    saved = []

    def save_cache(force):
        if pub.kline_cache._lock.acquire(timeout=1):
            try:
                saved.append((force, dict(pub.kline_cache._shared_cache)))
            finally:
                pub.kline_cache._lock.release()

    pub.save_cache = save_cache
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow_isin(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            entered.set()
            assert release.wait(3)
        return np.isin(*args, **kwargs)

    np_api = SimpleNamespace(**vars(np))
    np_api.isin = slow_isin
    monkeypatch.setattr(rds, "np", np_api)
    try:
        pub.update_batch(frame[["code"]])
        assert entered.wait(2)
        pub.stop()
    finally:
        release.set()
        wait_for_gap_scan(pub)
    assert saved == [(True, original)]
    assert pub.kline_cache._shared_cache == original
    assert pub.data_version == 0 and not pub.backfilled_codes_today and not pub.bad_gap_codes


def test_tk_gap_merge_rebases_in_place_realtime_edits(gap_publisher, monkeypatch):
    import numpy as np
    import realtime_data_service as rds

    pub, _ = gap_publisher
    start = int(datetime.datetime.fromisoformat("2025-06-09T09:40:00+08:00").timestamp())
    frame = pd.DataFrame({"code": "000001", "time": [start, start + 60], "close": [10.0, 11.0]})
    cache = pub.kline_cache
    cache.from_dataframe(frame.iloc[:1])
    before, release = threading.Event(), threading.Event()

    def delayed_isin(*args):
        before.set()
        assert release.wait(3)
        return np.isin(*args)

    monkeypatch.setattr(rds, "np", SimpleNamespace(**dict(vars(np), isin=delayed_isin)))
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(cache._restore_dataframe, frame, True)
        try:
            assert before.wait(2)
            with cache._lock:
                cache._shared_cache["000001"][-1].close = 12.5
        finally:
            release.set()
        assert future.result(timeout=3)
    assert list(cache._shared_cache["000001"].raw_array["close"]) == [12.5, 11.0]


@pytest.mark.parametrize('field,value', [('high', 11.), ('volume', 101.)])
def test_publisher_deduplicates_batch_identity_and_handles_unsampled_changes(monkeypatch, field, value):
    import realtime_data_service as rds

    monkeypatch.setattr(rds.cct, 'get_work_time_duration', lambda: True)
    monkeypatch.setattr(rds.cct, 'get_trade_date_status', lambda: True)
    monkeypatch.setattr(rds, 'datetime', SimpleNamespace(
        fromtimestamp=lambda _value: datetime.datetime(2026, 11, 25, 9, 30)))
    publisher = rds.DataPublisher.__new__(rds.DataPublisher)
    publisher.simulation_mode = True
    publisher._code_to_name = {}
    publisher.emotion_tracker = Mock()
    publisher.emotion_baseline = Mock()
    publisher.emotion_baseline.get_last_calc_date.return_value = '2026-11-25'
    publisher.emotion_baseline._initial_calc_done = True
    publisher.kline_cache = Mock()
    publisher.kline_cache.get_v_reversal_pool.return_value = set()
    publisher.subscribers = {}
    publisher.racing_detector = None
    publisher._last_update_date = None
    publisher._last_batch_fp = ''
    publisher.update_count = 0
    publisher.data_version = 0
    publisher.verbose = False
    publisher.total_rows_processed = 0
    publisher.batch_rates_dq = deque(maxlen=10)
    publisher.save_cache = Mock()
    frame = pd.DataFrame({'code': [f'{i:06d}' for i in range(200)],
                          'name': ['stock'] * 200, 'trade': [10.] * 200,
                          'volume': [100.] * 200, 'high': [10.] * 200})
    frame.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 1)
    publisher._apply_batch(frame)
    publisher._apply_batch(frame.copy())
    assert publisher.update_count == 1
    changed = frame.copy()
    changed.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 2)
    changed.loc[77, field] = value
    publisher._apply_batch(changed)
    assert publisher.update_count == 2, f'{field} change on an unsampled stock was dropped'
    assert publisher.kline_cache.update_batch.call_count == 2
