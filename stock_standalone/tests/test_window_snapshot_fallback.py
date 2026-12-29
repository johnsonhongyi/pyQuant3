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


def test_config_routing_uses_primary_monitor_dpi_and_supports_manual_override(tmp_path, monkeypatch):
    host = WindowMixin()
    host.scale_factor = 1.5  # 模拟双屏时窗口被拖到 150% 副屏
    base_cfg = str(tmp_path / "window_config.json")
    rdp_cfg = str(tmp_path / "scale2_window_config.json")

    monkeypatch.setattr("dpi_utils.is_rdp_session", lambda: False)
    monkeypatch.setattr("dpi_utils.get_primary_monitor_dpi_scale", lambda fallback=1.0: 2.0)
    # 主屏 200% 时，即使窗口拖动导致 scale_factor 变 1.5，仍稳定路由到 scale2_window_config.json
    assert host._get_config_routing_scale() == 2.0
    assert host._get_config_file_path(base_cfg) == rdp_cfg
    assert host._get_config_file_path(rdp_cfg) == rdp_cfg

    # 主屏 150% 本地环境 -> window_config.json
    monkeypatch.setattr("dpi_utils.get_primary_monitor_dpi_scale", lambda fallback=1.0: 1.5)
    assert host._get_config_file_path(base_cfg) == base_cfg

    # RDP 环境即使主屏 150% 仍走 scale2_window_config.json
    monkeypatch.setattr("dpi_utils.is_rdp_session", lambda: True)
    assert host._get_config_file_path(base_cfg) == rdp_cfg
    assert host._get_config_file_path(rdp_cfg) == rdp_cfg

    # 手动锁定常规档 / 高DPI档 / 恢复自动识别
    assert host.set_config_profile_override("standard") == "standard"
    assert host._get_config_file_path(base_cfg) == base_cfg
    assert host._get_config_file_path(rdp_cfg) == base_cfg
    info_std = host.get_config_profile_info(base_cfg)
    assert info_std["is_manual_override"] is True and "手动锁定" in info_std["env_summary"]

    monkeypatch.setattr("dpi_utils.is_rdp_session", lambda: False)
    monkeypatch.setattr("dpi_utils.get_primary_monitor_dpi_scale", lambda fallback=1.0: 1.5)
    assert host.set_config_profile_override("high_dpi") == "high_dpi"
    assert host._get_config_file_path(base_cfg) == rdp_cfg

    assert host.set_config_profile_override(None) == "standard"
    assert host.get_config_profile_override() is None
    assert host._get_config_file_path(base_cfg) == base_cfg


def test_profiles_keep_independent_slots_and_allow_cross_profile_view_and_restore(tmp_path, monkeypatch):
    primary = tmp_path / "window_config.json"
    companion = tmp_path / "scale2_window_config.json"

    primary.write_text(json.dumps({
        "manual_snapshot": {"slot": 1, "date_ymd": "2026-10-23", "timestamp": 1792751150.0, "windows": {"main_window": {"x": 10, "y": 20, "width": 1000, "height": 500}, **{f"w{i}": {} for i in range(9)}}},
        "manual_snapshot_1": {"slot": 1, "date_ymd": "2026-10-23", "timestamp": 1792751150.0, "windows": {"main_window": {"x": 10, "y": 20, "width": 1000, "height": 500}, **{f"w{i}": {} for i in range(9)}}},
        "manual_snapshot_2": {"slot": 2, "date_ymd": "2026-09-27", "timestamp": 1790502823.0, "windows": {"main_window": {"x": 1, "y": 2, "width": 300, "height": 200}, **{f"w{i}": {} for i in range(11)}}},
        "manual_snapshot_3": {"slot": 3, "date_ymd": "2026-10-15", "timestamp": 1792056715.0, "windows": {"main_window": {"x": 3, "y": 4, "width": 400, "height": 300}, **{f"w{i}": {} for i in range(9)}}},
        "last_snapshot_slot": 1,
    }), encoding="utf-8")

    companion.write_text(json.dumps({
        "manual_snapshot": {"slot": 1, "date_ymd": "2026-12-25", "timestamp": 1798165567.0, "windows": {"main_window": {"x": 236, "y": 480, "width": 1540, "height": 522}, **{f"w{i}": {} for i in range(20)}}},
        "manual_snapshot_1": {"slot": 1, "date_ymd": "2026-12-25", "timestamp": 1798165567.0, "windows": {"main_window": {"x": 236, "y": 480, "width": 1540, "height": 522}, **{f"w{i}": {} for i in range(20)}}},
        "manual_snapshot_2": {"slot": 2, "date_ymd": "2026-09-27", "timestamp": 1790502823.0, "windows": {"main_window": {"x": 1, "y": 2, "width": 300, "height": 200}, **{f"w{i}": {} for i in range(11)}}},
        "manual_snapshot_3": {"slot": 3, "date_ymd": "2026-11-19", "timestamp": 1795054845.0, "windows": {"main_window": {"x": 236, "y": 482, "width": 1540, "height": 522}, **{f"w{i}": {} for i in range(10)}}},
        "last_snapshot_slot": 1,
    }), encoding="utf-8")

    host = Host()
    # 默认查看当前档（standard -> window_config.json），保留本档 10/23 快照不被另一档遮蔽
    info_std = host.get_snapshot_slots_info(str(primary), profile="standard")
    assert info_std[1]["date_ymd"] == "2026-10-23" and info_std[1]["window_count"] == 10 and info_std[1]["from_fallback"] is False
    assert info_std[3]["date_ymd"] == "2026-10-15" and info_std[3]["window_count"] == 10

    # 显式跨档查看另一档（high_dpi -> scale2_window_config.json）
    info_hi = host.get_snapshot_slots_info(str(primary), profile="high_dpi")
    assert info_hi[1]["date_ymd"] == "2026-12-25" and info_hi[1]["window_count"] == 21 and info_hi[1]["from_fallback"] is False
    assert info_hi[3]["date_ymd"] == "2026-11-19" and info_hi[3]["window_count"] == 11

    restored = []
    host.collect_all_open_windows = lambda: {"main_window": object()}
    monkeypatch.setattr("tk_gui_modules.window_mixin.clamp_window_to_screens", lambda x, y, w, h: (x, y))
    monkeypatch.setattr("tk_gui_modules.window_mixin.ensure_window_restored_and_visible", lambda win, w, h, x, y: restored.append((w, h, x, y)))

    # 本档恢复 vs 跨档恢复
    assert host.restore_all_windows_snapshot(slot=1, file_path=str(primary), profile="standard") == (1, ["main_window"])
    assert host.restore_all_windows_snapshot(slot=1, file_path=str(primary), profile="high_dpi") == (1, ["main_window"])
    assert restored == [(1000, 500, 10, 20), (1540, 522, 236, 480)]
    # 跨档恢复绝不篡改本档快照
    assert json.loads(primary.read_text(encoding="utf-8"))["manual_snapshot_1"]["date_ymd"] == "2026-10-23"


def test_save_snapshot_preserves_profile_isolation_and_supports_explicit_target_profile(tmp_path):
    primary = tmp_path / "window_config.json"
    companion = tmp_path / "scale2_window_config.json"
    primary.write_text(json.dumps({"manual_snapshot_2": {"date_ymd": "2026-10-01", "windows": {"main_window": {}}}}), encoding="utf-8")
    companion.write_text(json.dumps({"manual_snapshot_2": {"date_ymd": "2026-12-01", "windows": {"main_window": {}}}}), encoding="utf-8")

    host = Host()
    res_std = host.save_all_windows_snapshot(slot=2, file_path=str(primary), profile="standard")
    assert res_std["success"] is True and res_std["profile"] == "standard"

    d_primary = json.loads(primary.read_text(encoding="utf-8"))
    d_companion = json.loads(companion.read_text(encoding="utf-8"))
    assert d_primary["manual_snapshot_2"]["profile"] == "standard"
    # 另一档未被覆盖
    assert d_companion["manual_snapshot_2"]["date_ymd"] == "2026-12-01"

    # 显式保存到 high_dpi 只修改 scale2_window_config.json
    res_hi = host.save_all_windows_snapshot(slot=3, file_path=str(primary), profile="high_dpi")
    assert res_hi["success"] is True and res_hi["profile"] == "high_dpi"
    d_primary_after = json.loads(primary.read_text(encoding="utf-8"))
    d_companion_after = json.loads(companion.read_text(encoding="utf-8"))
    assert "manual_snapshot_3" not in d_primary_after
    assert d_companion_after["manual_snapshot_3"]["profile"] == "high_dpi"
    assert d_companion_after["manual_snapshot_2"]["date_ymd"] == "2026-12-01"


def test_load_window_position_qt_falls_back_to_companion_config(tmp_path, monkeypatch):
    primary = tmp_path / "window_config.json"
    companion = tmp_path / "scale2_window_config.json"
    primary.write_text(json.dumps({}), encoding="utf-8")
    companion.write_text(json.dumps({"qt_panel": {"x": 120, "y": 80, "width": 640, "height": 480}}), encoding="utf-8")

    class FakeQtWin:
        def __init__(self):
            self.geom = None
        def setGeometry(self, x, y, w, h):
            self.geom = (x, y, w, h)

    monkeypatch.setattr("tk_gui_modules.window_mixin.clamp_window_to_screens", lambda x, y, w, h: (x, y))
    win = FakeQtWin()
    res = Host().load_window_position_qt(win, "qt_panel", file_path=str(primary))
    assert res == (640, 480, 120, 80)
    assert win.geom == (120, 80, 640, 480)
