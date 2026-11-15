import json
import subprocess
import sys
import os
import pytest

from tk_gui_modules.window_mixin import WindowMixin


class Host(WindowMixin):
    def _get_dpi_scale_factor(self):
        return 1.0

    def _get_config_file_path(self, path, scale):
        return path

    def collect_all_open_windows(self):
        return {}


def test_missing_local_slots_fall_back_to_remote_config(tmp_path):
    primary = tmp_path / "window_config.json"
    primary.write_text('{"keep": true}', encoding="utf-8")
    snapshot = {"date_ymd": "2026-10-23", "windows": {"main_window": {}}}
    (tmp_path / "scale2_window_config.json").write_text(
        json.dumps({"manual_snapshot_1": snapshot}), encoding="utf-8"
    )
    info = Host().get_snapshot_slots_info(str(primary))
    assert info[1]["exists"] and info[1]["window_count"] == 1
    assert not info[2]["exists"]
    assert json.loads(primary.read_text(encoding="utf-8")) == {"keep": True}


def test_primary_snapshot_has_priority(tmp_path):
    primary = tmp_path / "window_config.json"
    primary.write_text(json.dumps({"manual_snapshot_1": {"date_ymd": "2026-11-15", "windows": {"a": {}}}}), encoding="utf-8")
    (tmp_path / "scale2_window_config.json").write_text(json.dumps({"manual_snapshot_1": {"date_ymd": "2026-10-23", "windows": {"a": {}, "b": {}}}}), encoding="utf-8")
    info = Host().get_snapshot_slots_info(str(primary))
    assert info[1]["date_ymd"] == "2026-11-15"
    assert info[1]["window_count"] == 1


def test_remote_config_can_fall_back_to_local(tmp_path):
    primary = tmp_path / "scale2_window_config.json"
    primary.write_text('{}', encoding="utf-8")
    (tmp_path / "window_config.json").write_text(json.dumps({"manual_snapshot_3": {"windows": {"a": {}}}}), encoding="utf-8")
    info = Host().get_snapshot_slots_info(str(primary))
    assert info[3]["exists"] and "备用配置" in info[3]["label"]


def test_corrupt_primary_is_not_overwritten_on_position_save(tmp_path):
    primary = tmp_path / "window_config.json"
    primary.write_text('{invalid', encoding="utf-8")
    class Window:
        def update_idletasks(self):
            pass
        def geometry(self):
            return "300x400+1+2"
    Host().save_window_position(Window(), "main_window", str(primary))
    assert primary.read_text(encoding="utf-8") == '{invalid'


def test_corrupt_primary_reports_snapshot_save_failure(tmp_path):
    primary = tmp_path / "window_config.json"
    primary.write_text('{invalid', encoding="utf-8")
    result = Host().save_all_windows_snapshot(slot=1, file_path=str(primary))
    assert result["success"] is False
    assert primary.read_text(encoding="utf-8") == '{invalid'


def test_restore_uses_fallback_slot(tmp_path, monkeypatch):
    primary = tmp_path / "window_config.json"
    primary.write_text('{}', encoding="utf-8")
    (tmp_path / "scale2_window_config.json").write_text(json.dumps({"manual_snapshot_2": {"windows": {"main_window": {"x": 1, "y": 2, "width": 300, "height": 400}}}}), encoding="utf-8")
    host = Host()
    host.collect_all_open_windows = lambda: {"main_window": object()}
    restored = []
    monkeypatch.setattr("tk_gui_modules.window_mixin.clamp_window_to_screens", lambda x, y, w, h: (x, y))
    monkeypatch.setattr("tk_gui_modules.window_mixin.ensure_window_restored_and_visible", lambda win, w, h, x, y: restored.append((w, h, x, y)))
    assert host.restore_all_windows_snapshot(file_path=str(primary), slot=2) == (1, ["main_window"])
    assert restored == [(300, 400, 1, 2)]


def test_concurrent_process_writes_preserve_distinct_keys(tmp_path):
    path = tmp_path / "window_config.json"
    path.write_text('{"manual_snapshot_1":{"windows":{"main_window":{}}}}', encoding="utf-8")
    code = '''
import sys
from ats.ui.styles import save_config_nodes, save_config_nested_nodes
path, prefix = sys.argv[1:]
for i in range(20):
    if not save_config_nodes({prefix + str(i): i}, config_path=path):
        raise SystemExit(1)
    if not save_config_nested_nodes("shared", {prefix + str(i): i}, path):
        raise SystemExit(1)
'''
    processes = [subprocess.Popen([sys.executable, "-c", code, str(path), prefix]) for prefix in ("tk_", "ats_")]
    assert [process.wait(timeout=60) for process in processes] == [0, 0]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "manual_snapshot_1" in data
    assert all(data[f"{prefix}{i}"] == i for prefix in ("tk_", "ats_") for i in range(20))
    assert all(data["shared"][f"{prefix}{i}"] == i for prefix in ("tk_", "ats_") for i in range(20))


def test_shutdown_archive_skips_unchanged_and_archives_changes(tmp_path, monkeypatch):
    import logging
    import ats.archive_policy
    from monitor_utils import archive_file_tools
    day = ["2026-11-11"]
    monkeypatch.setattr(ats.archive_policy, "archive_window", lambda: ("close", day[0]))
    archive = tmp_path / "archives"
    for name in ("window_config", "scale2_window_config"):
        source = tmp_path / (name + ".json")
        source.write_text('{"position": 1}', encoding="utf-8")
        day[0] = "2026-11-11"
        archive_file_tools(str(source), name, str(archive), logging.getLogger(__name__))
        day[0] = "2026-11-12"
        archive_file_tools(str(source), name, str(archive), logging.getLogger(__name__))
        assert len(list(archive.glob(name + "_*.json"))) == 1
        source.write_text('{"position": 2}', encoding="utf-8")
        archive_file_tools(str(source), name, str(archive), logging.getLogger(__name__))
        assert len(list(archive.glob(name + "_*.json"))) == 2


def test_nested_update_preserves_invalid_file(tmp_path):
    from ats.ui.styles import save_config_nested_nodes
    path = tmp_path / "window_config.json"
    path.write_text('{invalid', encoding="utf-8")
    assert not save_config_nested_nodes("panel", {"enabled": True}, str(path))
    assert path.read_text(encoding="utf-8") == '{invalid'


@pytest.mark.parametrize("contents", ["", "[]", "null", "42"])
def test_node_update_does_not_replace_invalid_config(tmp_path, contents):
    from ats.ui.styles import save_config_nodes
    path = tmp_path / "window_config.json"
    path.write_text(contents, encoding="utf-8")
    assert not save_config_nodes({"position": 1}, config_path=str(path))
    assert path.read_text(encoding="utf-8") == contents


@pytest.mark.skipif(os.name != "nt", reason="Windows byte lock")
def test_shared_file_lock_blocks_writer_without_named_mutex(tmp_path):
    import msvcrt
    from ats.ui.styles import _config_process_lock
    path = tmp_path / "window_config.json"
    path.write_text('{}', encoding="utf-8")
    lock = open(str(path) + ".lock", "w+b")
    try:
        lock.write(b"0")
        lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        code = '''
import sys
from ats.ui.styles import _config_process_lock
try:
    with _config_process_lock(sys.argv[1], timeout_ms=150):
        raise SystemExit(2)
except TimeoutError:
    raise SystemExit(0)
'''
        assert subprocess.run([sys.executable, "-c", code, str(path)], timeout=30).returncode == 0
    finally:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        lock.close()
    with _config_process_lock(str(path), timeout_ms=150):
        pass


@pytest.mark.skipif(os.name != "nt", reason="Windows named mutex")
def test_old_session_mutex_still_blocks_new_writer(tmp_path):
    import ctypes
    import hashlib
    from ctypes import wintypes
    path = tmp_path / "window_config.json"
    path.write_text('{}', encoding="utf-8")
    normalized = os.path.normcase(os.path.abspath(path))
    name = "Local\\pyQuant3_config_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateMutexW(None, False, name)
    assert handle and kernel.WaitForSingleObject(handle, 1000) == 0
    try:
        code = '''
import sys
from ats.ui.styles import _config_process_lock
try:
    with _config_process_lock(sys.argv[1], timeout_ms=150):
        raise SystemExit(2)
except TimeoutError:
    raise SystemExit(0)
'''
        assert subprocess.run([sys.executable, "-c", code, str(path)], timeout=30).returncode == 0
    finally:
        kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def test_nested_update_creates_missing_parent_dir(tmp_path):
    from ats.ui.styles import save_config_nested_nodes
    nested_cfg = tmp_path / "missing_dir" / "window_config.json"
    assert save_config_nested_nodes("panel", {"enabled": True}, str(nested_cfg))
    assert json.loads(nested_cfg.read_text(encoding="utf-8")) == {"panel": {"enabled": True}}


def test_window_manager_visual_save_preserves_corrupt_and_existing_keys(tmp_path):
    from webTools.window_manager.ui import WindowMixin as ManagerWindowMixin

    class FakeGeom:
        def x(self): return 10
        def y(self): return 20
        def width(self): return 800
        def height(self): return 600

    class FakeWin:
        def geometry(self): return FakeGeom()

    class ManagerHost(ManagerWindowMixin):
        def _get_dpi_scale_factor(self): return 1.0
        def _get_config_file_path(self, file_path, scale): return file_path

    host = ManagerHost()
    corrupt_cfg = tmp_path / "corrupt_window_config.json"
    corrupt_cfg.write_text("{invalid", encoding="utf-8")
    host.save_window_position_qt_visual(FakeWin(), "mgr_win", file_path=str(corrupt_cfg), force=True)
    assert corrupt_cfg.read_text(encoding="utf-8") == "{invalid"

    valid_cfg = tmp_path / "valid_window_config.json"
    valid_cfg.write_text(json.dumps({"manual_snapshot_1": {"windows": {"main_window": {}}}}), encoding="utf-8")
    host.save_window_position_qt_visual(FakeWin(), "mgr_win", file_path=str(valid_cfg), force=True)
    saved = json.loads(valid_cfg.read_text(encoding="utf-8"))
    assert "manual_snapshot_1" in saved
    assert saved["mgr_win"] == {"x": 10, "y": 20, "width": 800, "height": 600}
