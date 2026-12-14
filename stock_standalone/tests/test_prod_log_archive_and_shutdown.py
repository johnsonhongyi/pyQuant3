# -*- coding: utf-8 -*-
import os
import sys
import types
from pathlib import Path
from unittest import mock

import linkage_storage
from JohnsonUtil.buffered_log import BufferedRamLogHandler
from ats.fusion import hot_pool as hp


def test_archive_one_log_permission_error_cleans_tmp_and_falls_back(tmp_path, monkeypatch):
    runtime_dir = tmp_path / "ram"
    runtime_dir.mkdir()
    local_dir = tmp_path / "local"
    local_dir.mkdir()

    runtime_log = runtime_dir / "instock_tk.log"
    local_log = local_dir / "instock_tk.log"
    runtime_log.write_bytes(b"line1\nline2\n")
    local_log.write_bytes(b"old\n")

    real_replace = os.replace

    def fake_replace(src, dst):
        if Path(dst) == local_log:
            raise PermissionError(5, "Access is denied", str(src), None, str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fake_replace)

    linkage_storage._archive_one(runtime_log, local_log, file_limit=1024, force=True, timeout=1.0)

    assert local_log.read_bytes() == b"line1\nline2\n"
    assert not local_dir.joinpath("instock_tk.log.closing.tmp").exists()


def test_archive_one_non_log_permission_error_cleans_tmp_and_raises(tmp_path, monkeypatch):
    runtime_dir = tmp_path / "ram"
    runtime_dir.mkdir()
    local_dir = tmp_path / "local"
    local_dir.mkdir()

    runtime_json = runtime_dir / "state.json"
    local_json = local_dir / "state.json"
    runtime_json.write_bytes(b'{"a":1}')
    local_json.write_bytes(b'{"a":0}')

    def fake_replace(src, dst):
        raise PermissionError(5, "Access is denied", str(src), None, str(dst))

    monkeypatch.setattr(os, "replace", fake_replace)

    try:
        linkage_storage._archive_one(runtime_json, local_json, file_limit=1024, force=True, timeout=1.0)
        assert False, "Expected PermissionError"
    except PermissionError:
        pass

    assert not local_dir.joinpath("state.json.closing.tmp").exists()


def test_buffered_ram_log_handler_disables_archive_in_child_process(tmp_path, monkeypatch):
    local_log = tmp_path / "instock_tk.log"
    ram_log = tmp_path / "ram_instock_tk.log"
    captured = {}

    def fake_runtime_file(local_path, max_bytes=4 * 1024 * 1024, archive=True):
        captured["archive"] = archive
        return str(ram_log)

    monkeypatch.setattr(linkage_storage, "runtime_file", fake_runtime_file)

    fake_proc = types.SimpleNamespace(name="DataFetchProcess")
    import multiprocessing as mp
    monkeypatch.setattr(mp, "current_process", lambda: fake_proc)

    handler = BufferedRamLogHandler(str(local_log), maxBytes=1024, encoding="utf-8", delay=True)
    try:
        import logging
        record = logging.LogRecord(
            name="test", level=logging.INFO, pathname=__file__, lineno=1,
            msg="hello child", args=(), exc_info=None,
        )
        handler.emit(record)
        handler.flush()
        assert captured["archive"] is False
    finally:
        handler.close()


def test_shadow_close_skips_async_spawn_when_worker_not_alive(tmp_path, monkeypatch):
    from ats.fusion.shadow import FusionShadow
    from ats.fusion.hot_pool import HotPoolState

    shadow = FusionShadow.__new__(FusionShadow)
    shadow._log_dir = str(tmp_path)
    shadow._fh = None
    shadow._lock = __import__("threading").Lock()
    shadow._hot_pool_step_lock = __import__("threading").Lock()
    shadow._stats = {"errors": 0}
    shadow.hot_pool = HotPoolState()
    shadow.hot_pool.current_trade_date = "2026-12-14"
    shadow.hot_pool.last_valid_ts = 1765695600.0
    shadow.stop_hot_pool_observer = lambda: None
    shadow.write_checkpoint = lambda *a, **kw: None
    shadow._prepare_tracker_save_locked = lambda force=False: None
    shadow._flush_tracker_payload = lambda payload: None

    calls = []
    monkeypatch.setattr(hp, "is_snapshot_worker_alive", lambda: False)
    monkeypatch.setattr(hp, "save_hot_pool_state_async", lambda *a, **kw: calls.append("async"))
    monkeypatch.setattr(hp, "flush_hot_pool_saves", lambda timeout=5.0, allow_spawn=True: (calls.append(("flush", allow_spawn)), True)[1])
    monkeypatch.setattr(hp, "save_hot_pool_shutdown_snapshot", lambda *a, **kw: (calls.append("shutdown"), True)[1])

    shadow.close()

    assert "async" not in calls
    assert calls == [("flush", False), "shutdown"]


def test_shadow_close_logs_error_when_shutdown_snapshot_fails_with_dead_worker(tmp_path, monkeypatch, caplog):
    from ats.fusion.shadow import FusionShadow
    from ats.fusion.hot_pool import HotPoolState

    shadow = FusionShadow.__new__(FusionShadow)
    shadow._log_dir = str(tmp_path)
    shadow._fh = None
    shadow._lock = __import__("threading").Lock()
    shadow._hot_pool_step_lock = __import__("threading").Lock()
    shadow._stats = {"errors": 0}
    shadow.hot_pool = HotPoolState()
    shadow.hot_pool.current_trade_date = "2026-12-14"
    shadow.hot_pool.last_valid_ts = 1765695600.0
    shadow.stop_hot_pool_observer = lambda: None
    shadow.write_checkpoint = lambda *a, **kw: None
    shadow._prepare_tracker_save_locked = lambda force=False: None
    shadow._flush_tracker_payload = lambda payload: None

    monkeypatch.setattr(hp, "is_snapshot_worker_alive", lambda: False)
    monkeypatch.setattr(hp, "flush_hot_pool_saves", lambda timeout=5.0, allow_spawn=True: True)
    monkeypatch.setattr(hp, "save_hot_pool_shutdown_snapshot", lambda *a, **kw: False)

    with caplog.at_level("ERROR"):
        shadow.close()

    assert any("热榜退出检查点未确认本地持久化" in rec.message for rec in caplog.records)


def test_flush_hot_pool_saves_allow_spawn_false_clears_stale_pending(monkeypatch):
    submitted = []

    class DummyExecutor:
        def submit(self, *args, **kwargs):
            submitted.append(args)
            raise AssertionError("should not submit when allow_spawn=False and worker is dead")

    monkeypatch.setattr(hp, "is_snapshot_worker_alive", lambda: False)
    monkeypatch.setattr(hp, "_hot_pool_writer_executor", DummyExecutor())
    monkeypatch.setattr(hp, "_last_save_future", None)
    monkeypatch.setattr(hp, "_ACTIVE_RAM_LOCAL_PAIRS", {})
    with hp._SAVE_DISPATCH_LOCK:
        hp._pending_hot_pool_saves.clear()
        hp._pending_hot_pool_saves["stale"] = ("state", None, None)

    assert hp.flush_hot_pool_saves(timeout=1.0, allow_spawn=False) is True
    assert not submitted
    with hp._SAVE_DISPATCH_LOCK:
        assert "stale" not in hp._pending_hot_pool_saves


def test_archive_one_retries_transient_permission_error(tmp_path, monkeypatch):
    runtime_dir = tmp_path / "ram"
    runtime_dir.mkdir()
    local_dir = tmp_path / "local"
    local_dir.mkdir()

    runtime_json = runtime_dir / "state.json"
    local_json = local_dir / "state.json"
    runtime_json.write_bytes(b'{"ok":true}')
    local_json.write_bytes(b'{"ok":false}')

    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src, dst):
        if Path(dst) == local_json:
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise PermissionError(5, "transient lock")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    linkage_storage._archive_one(runtime_json, local_json, file_limit=1024, force=True, timeout=1.0)

    assert attempts["n"] == 2
    assert local_json.read_bytes() == b'{"ok":true}'
    assert not local_dir.joinpath("state.json.closing.tmp").exists()
