"""Isolated accelerated history/snapshot workload; explicitly excludes full GUI acceptance."""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import types


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="New, isolated output directory")
    parser.add_argument("--snapshot", required=True, help="Read-only input snapshot")
    parser.add_argument("--stocks", type=int, default=5500)
    parser.add_argument("--hours", type=float, default=4)
    parser.add_argument("--tick-seconds", type=int, default=10)
    parser.add_argument("--private-limit-mib", type=int, default=2048)
    parser.add_argument("--encode-limit-ms", type=float, default=200)
    args = parser.parse_args(argv)
    if not 1 <= args.stocks <= 10000 or not 0 < args.hours <= 4 or args.tick_seconds <= 0:
        parser.error("invalid workload size")
    import sys_utils
    source = sys_utils.safe_resolve_path(args.snapshot)
    if not source.exists():
        raise FileNotFoundError(str(source))
    output = sys_utils.safe_resolve_path(args.output)
    output.mkdir(parents=True, exist_ok=False)
    os.chdir(output)
    os.environ.update(INSTOCK_APP_ROOT=str(output), ATS_TEST_MODE="1", ATS_SYNTHETIC_QT_WORKLOAD="1", TEMP=str(output), TMP=str(output))
    tempfile.tempdir = str(output)
    def no_network(*a, **kw):
        raise RuntimeError("network is disabled in the isolated memory workload")
    socket.socket.connect = no_network
    socket.socket.connect_ex = no_network
    # Resolve the configured RAMDisk once before the filesystem audit hook.
    # Importing commonTips from inside that hook can recursively re-enter import.
    try:
        from JohnsonUtil import commonTips as cct
        ram_path = cct.get_ramdisk_dir()
        ram_root = os.path.normcase(os.path.abspath(ram_path)) if ram_path else ""
    except (ImportError, OSError, AttributeError, RuntimeError):
        ram_root = ""
    output_key = os.path.normcase(str(output))
    source_key = os.path.normcase(str(source))
    def filesystem_guard(event, values):
        if event != "open" or not isinstance(values[0], (str, bytes, os.PathLike)):
            return
        path = os.path.normcase(os.path.abspath(os.fsdecode(values[0])))
        if path == os.path.normcase(os.path.abspath(os.devnull)):
            return
        mode, flags = values[1], values[2]
        writing = (isinstance(mode, str) and any(char in mode for char in "wax+")) or bool(
            flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
        try:
            inside = os.path.commonpath([output_key, path]) == output_key
        except ValueError:
            inside = False
        if writing and not inside:
            raise PermissionError("stress writes must remain inside its output directory")
        if inside or path == source_key:
            return
        # 放行：当前可执行文件自身及系统临时文件
        if path == os.path.normcase(os.path.abspath(sys.executable)):
            return
        if ram_root:
            try:
                in_ramdisk = os.path.commonpath([ram_root, path]) == ram_root
            except ValueError:
                in_ramdisk = False
            if in_ramdisk:
                raise PermissionError("production RAMDisk cache is excluded from this workload")
    sys.addaudithook(filesystem_guard)
    # sector/context imports otherwise initialize the live HDF/Sina provider.
    hdf_provider = types.ModuleType("JSONData.tdx_hdf5_api")
    hdf_provider._HDF_GLOBAL_LOCK = threading.RLock()
    sys.modules["JSONData.tdx_hdf5_api"] = hdf_provider
    paths = types.ModuleType("sys_utils")
    paths.get_app_root = lambda: str(output)
    paths.get_base_path = lambda *parts: str(output.joinpath(*parts))
    paths.get_conf_path = lambda name, *a, **kw: str(output / name)
    paths.resolve_stock_name = lambda code, *a, **kw: str(code)
    paths.safe_resolve_path = sys_utils.safe_resolve_path
    sys.modules["sys_utils"] = paths

    import psutil
    from ats.fusion import hot_pool as hp
    from ats.fusion.hot_pool_history import record_strength
    from ats.snapshot_codec import client
    # No daily/minute caches, external membership maps, UI or order kernel are opened.
    class Sectors:
        def get(self, code):
            return "synthetic"
    class Themes:
        def get(self, code):
            return []
    hp.get_sector_map = lambda: Sectors()
    hp.get_theme_map = lambda: Themes()
    hp._is_running_pytest = lambda: True
    hp._pytest_state_root = str(output)
    process = psutil.Process()
    samples, peaks, stop = [], {"private": 0, "working_set": 0}, threading.Event()
    def memory():
        private = working_set = 0
        for member in [process] + process.children(recursive=True):
            try:
                value = member.memory_info()
                private += int(getattr(value, "private", value.rss))
                working_set += int(value.rss)
            except psutil.Error:
                pass
        return dict(private=private, working_set=working_set)
    def monitor():
        while not stop.wait(.05):
            value = memory()
            for key in peaks:
                peaks[key] = max(peaks[key], value[key])
    sampler = threading.Thread(target=monitor, daemon=True)
    sampler.start()
    started = time.perf_counter()
    captured = source.read_bytes()
    input_digest = hashlib.sha256(captured).hexdigest()
    pool = hp.HotPoolState.from_dict(json.loads(captured))
    del captured
    input_rows = sum(map(len, pool.observation_history.values()))
    codes = list(pool.observation_history)[:args.stocks]
    for index in range(10000):
        code = f"{600000 + index:06d}"
        if len(codes) >= args.stocks:
            break
        if code not in codes:
            codes.append(code)
    next_day = dt.date.fromisoformat(pool.current_trade_date) + dt.timedelta(days=1)
    while next_day.weekday() >= 5:
        next_day += dt.timedelta(days=1)
    day = next_day.isoformat()
    begin = dt.datetime.combine(next_day, dt.time(9, 30)).timestamp()
    pool.current_trade_date = day
    for stock in list(pool.seats.values()) + list(pool.candidates.values()):
        stock.trade_date = day
    strength = dict(stage="TREND_HOLD", score=80., qualified=True, vwap_supported=True,
                    volume_ratio=1.2, cost_aligned=True, hold_days=8, reason="qualified",
                    daily_turnover=dict(status="observed", samples=10),
                    local_turnover=dict(status="direction_estimate", observed_amount_yuan=1e8,
                                        direction_amount_yuan=1e7, volume_ratio=1.2))
    updates, encode_ms, checkpoint_bytes, checkpoint_ms, freeze_ms = 0, [], 0, [], []
    last_report = 0
    failed = []
    try:
        steps = int(args.hours * 3600 / args.tick_seconds)
        for step in range(steps):
            elapsed = (step + 1) * args.tick_seconds
            stamp = begin + elapsed + (5400 if elapsed > 7200 else 0)
            strength["score"] = 70. + step % 20
            strength["stage"] = ("TREND_HOLD", "BREAKOUT", "RECLAIM")[step % 3]
            for code in codes:
                record_strength(pool.observation_history, code, day, stamp,
                                10. + (step % 50) / 100, strength, "synthetic_stress")
            updates += len(codes)
            if memory()["private"] > args.private_limit_mib * 1048576:
                failed.append("private_memory_limit_exceeded")
                break
            if elapsed - last_report >= 3600 or step == steps - 1:
                pool.last_valid_ts = stamp
                tick = time.perf_counter()
                if not hp.save_hot_pool_state(pool, str(output)):
                    raise RuntimeError("checkpoint save failed")
                checkpoint_ms.append((time.perf_counter() - tick) * 1000)
                encode_ms.append(pool._snapshot_metrics["lock_ms"])
                freeze_ms.append(pool._snapshot_metrics.get("freeze_ms", 0))
                checkpoint_bytes += pool._snapshot_metrics.get("checkpoint_bytes", 0) + pool._snapshot_metrics.get("ui_bytes", 0)
                restored = hp.load_hot_pool_state(day, str(output))
                if restored is None or restored.last_valid_ts != stamp:
                    raise RuntimeError("checkpoint recovery timestamp mismatch")
                if restored.observation_history[codes[0]][-1]["first_ts"] != begin + args.tick_seconds:
                    raise RuntimeError("checkpoint recovery first observation mismatch")
                del restored
                hp.load_hot_pool_ui_state(day, str(output))
                for _ in range(20):
                    hp.load_hot_pool_ui_state(day, str(output))
                sample = dict(virtual_hours=elapsed / 3600, updates=updates,
                              history_rows=sum(map(len, pool.observation_history.values())), **memory())
                samples.append(sample)
                print(json.dumps(sample), flush=True)
                last_report = elapsed
        if updates != steps * len(codes):
            failed.append("workload_incomplete")
        if len(samples) > 1 and samples[-1]["private"] - samples[0]["private"] > 100 * 1048576:
            failed.append("post_warmup_growth_over_100MiB")
        if encode_ms and max(encode_ms) > args.encode_limit_ms:
            failed.append("snapshot_encoding_latency_exceeded")
    except BaseException as exc:
        failed.append(type(exc).__name__)
        raise
    finally:
        stop.set()
        sampler.join(1)
        current = memory()
        for key in peaks:
            peaks[key] = max(peaks[key], current[key])
        if peaks["private"] > args.private_limit_mib * 1048576:
            failed.append("peak_private_memory_limit_exceeded")
        client.close()
        result = dict(scope="history/snapshot components; excludes GUI, IPC, full step_frame and real-time 4h soak",
                      external_hdf_provider_stubbed=True,
                      path_provider_stubbed=True,
                      runtime=str(sys.executable), frozen=bool(getattr(sys, "frozen", False) or "__compiled__" in globals()),
                      input_sha256=input_digest, stocks=len(codes), tick_seconds=args.tick_seconds,
                      requested_virtual_hours=args.hours, wall_seconds=time.perf_counter() - started,
                      workload_complete=updates == steps * len(codes),
                      updates=updates, initial_history_rows=input_rows, samples=samples,
                      peak_bytes=peaks, encode_ms=encode_ms, checkpoint_bytes=checkpoint_bytes,
                      snapshot_lock_ms=encode_ms, freeze_ms=freeze_ms, checkpoint_ms=checkpoint_ms,
                      memory_scope="parent plus codec child",
                      encode_limit_ms=args.encode_limit_ms,
                      memory_gate_passed=updates == steps * len(codes) and bool(samples) and not any(
                          "memory" in reason or "growth" in reason for reason in failed),
                      encoding_gate_passed=bool(encode_ms) and max(encode_ms) <= args.encode_limit_ms,
                      failure_reasons=sorted(set(failed)), passed=not failed and len(samples) > 0)
        (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result), flush=True)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
