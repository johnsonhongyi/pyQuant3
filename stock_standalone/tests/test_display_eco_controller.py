# -*- coding: utf-8 -*-
import datetime
import struct
import tempfile
import time
from pathlib import Path
from unittest import mock

import webTools.window_manager.display_eco_controller as dec
import webTools.window_manager.power_plan_manager as ppm


def _dt(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi)


class _FakeRegOps:
    def __init__(self, initial=None):
        self.store = dict(initial or {})
        self.writes = []
        self.deletes = []

    def read_value(self, subkey, name):
        return self.store.get((subkey, name))

    def write_value(self, subkey, name, value):
        self.store[(subkey, name)] = value
        self.writes.append((subkey, name, value))
        return True

    def delete_value(self, subkey, name):
        if (subkey, name) in self.store:
            del self.store[(subkey, name)]
            self.deletes.append((subkey, name))
            return True
        return False

    def enum_values(self, subkey):
        return [(name, val) for (sk, name), val in self.store.items() if sk == subkey]


def test_state_store_persistence_and_host_isolation():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "display_eco_state.json"
        ok = dec.DisplayEcoStateStore.save(
            {
                "auto_switched_to_internal": True,
                "saved_topology_file": "dual.json",
                "saved_internal_hz": 240,
                "last_dgpu_state": "D3",
            },
            path=p,
            host="PC-A",
        )
        assert ok is True
        st_a = dec.DisplayEcoStateStore.load(path=p, host="PC-A")
        st_b = dec.DisplayEcoStateStore.load(path=p, host="PC-B")
        assert st_a["auto_switched_to_internal"] is True
        assert st_a["saved_topology_file"] == "dual.json"
        assert st_a["saved_internal_hz"] == 240
        assert st_b["auto_switched_to_internal"] is False

        dec.DisplayEcoStateStore.clear_switched_flag(path=p, host="PC-A")
        st_a2 = dec.DisplayEcoStateStore.load(path=p, host="PC-A")
        assert st_a2["auto_switched_to_internal"] is False
        assert st_a2["saved_internal_hz"] == 0


def test_parse_cm_power_data_and_validate_nvidia_id():
    d0 = struct.pack("<II", 56, 1) + b"\x00" * 48
    d3 = struct.pack("<II", 56, 4) + b"\x00" * 48
    assert dec.parse_cm_power_data(d0) == "D0"
    assert dec.parse_cm_power_data(d3) == "D3"
    assert dec.parse_cm_power_data(b"") == "unknown"
    assert dec.parse_cm_power_data(struct.pack("<II", 56, 99)) == "unknown"

    assert dec.validate_nvidia_instance_id(r"PCI\VEN_10DE&DEV_28E0&SUBSYS_3C5117AA&REV_A1\4&1234&0&0009") is True
    assert dec.validate_nvidia_instance_id(r"PCI\VEN_1002&DEV_164E\4&1234") is False
    assert dec.validate_nvidia_instance_id(r"PCI\VEN_10DE&DEV_28E0 && calc.exe") is False
    assert dec.validate_nvidia_instance_id("") is False


def test_pin_apps_to_igpu_filters_windows_and_protects_high_perf():
    reg = _FakeRegOps({
        (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\already.exe"): "GpuPreference=1;",
        (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\game.exe"): "GpuPreference=2;",
    })
    res = dec.pin_apps_to_igpu(
        [
            r"D:\Apps\Weixin.exe",
            r"C:\Windows\explorer.exe",
            r"D:\Apps\already.exe",
            r"D:\Apps\game.exe",
        ],
        include_running_defaults=False,
        include_dgpu_processes=False,
        force=False,
        reg_ops=reg,
        exists_fn=lambda p: True,
    )
    assert res["pinned"] == [r"D:\Apps\Weixin.exe"]
    assert res["already_pinned"] == [r"D:\Apps\already.exe"]
    assert res["skipped_high_perf"] == [r"D:\Apps\game.exe"]
    assert res["errors"] == []
    assert reg.store[(dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Weixin.exe")] == "GpuPreference=1;"


def test_release_dgpu_shell_holders_never_kills_user_apps():
    killed_pids = []
    restarted = []
    procs = [
        "SearchHost.exe(1001)",
        "StartMenuExperienceHost.exe(1002)",
        "explorer.exe(2000)",
        "Weixin.exe(3001)",
        "Antigravity.exe(3002)",
    ]
    r1 = dec.release_dgpu_shell_holders(
        procs,
        allow_restart_explorer=False,
        kill_pid_fn=lambda pid: killed_pids.append(pid) or True,
        restart_explorer_fn=lambda: restarted.append(True) or True,
    )
    assert killed_pids == [1001, 1002]
    assert r1["explorer_found"] is True
    assert r1["explorer_restarted"] is False
    assert restarted == []
    assert r1["skipped_user_apps"] == ["weixin.exe(3001)", "antigravity.exe(3002)"]

    r2 = dec.release_dgpu_shell_holders(
        procs,
        allow_restart_explorer=True,
        kill_pid_fn=lambda pid: True,
        restart_explorer_fn=lambda: restarted.append(True) or True,
    )
    assert r2["explorer_restarted"] is True
    assert restarted == [True]


def _make_controller(td, **over):
    state_path = Path(td) / "eco_state.json"
    log_msgs = []
    events = []
    defaults = dict(
        state_path=state_path,
        query_topology_fn=lambda: {"active_count": 2, "has_external_connected": True},
        switch_topology_fn=lambda mode: events.append(("switch", mode)) or (True, mode),
        get_dgpu_state_fn=lambda: {"available": True, "instance_id": "PCI\\VEN_10DE&DEV_28E0", "state": "D3", "sleeping": True},
        inspect_dgpu_fn=lambda: events.append(("inspect",)) or {"available": True, "processes": ["SearchHost.exe(123)"]},
        release_shell_fn=lambda procs, allow_restart_explorer=False: events.append(("release", procs, allow_restart_explorer)) or {"killed": ["searchhost.exe(123)"], "explorer_restarted": False},
        is_task_registered_fn=lambda: True,
        is_admin_fn=lambda: False,
        run_reset_task_fn=lambda: events.append(("reset",)) or (True, "ok"),
        save_topology_fn=lambda: events.append(("save_topo",)) or (True, str(Path(td) / "topo.json")),
        restore_topology_fn=lambda fp: events.append(("restore_topo", fp)) or (True, "ok"),
        get_refresh_fn=lambda dev: 240,
        set_refresh_fn=lambda dev, hz: events.append(("set_hz", dev, hz)) or True,
        is_remote_session_fn=lambda: False,
        is_workstation_locked_fn=lambda: False,
        turn_off_monitor_fn=lambda: events.append(("screen_off",)) or True,
        sleep_fn=lambda s: None,
        monotonic_fn=lambda: 1000.0,
        on_log=log_msgs.append,
        on_display_restored=lambda: events.append(("callback_restored",)),
    )
    defaults.update(over)
    return dec.DisplayEcoController(**defaults), events, log_msgs, state_path


def test_controller_single_screen_skips_auto_switch():
    with tempfile.TemporaryDirectory() as td:
        ctrl, events, _, _ = _make_controller(td, query_topology_fn=lambda: {"active_count": 1, "has_external_connected": False})
        ok, msg = ctrl.enter_internal_eco({}, manual=False)
        # 仅内屏态与双屏切内屏后的流程一致：直接检测独显，已 D3 则成功返回且不切换拓扑
        assert ok is True
        assert "D3" in msg
        assert ("switch", "internal") not in events


def test_controller_layer1_reaches_d3_without_calling_nvidia_smi():
    with tempfile.TemporaryDirectory() as td:
        ctrl, events, _, sp = _make_controller(td)
        ok, _ = ctrl.enter_internal_eco({"display_eco_drop_refresh_60hz": True})
        assert ok is True
        assert ("switch", "internal") in events
        assert ("set_hz", dec.DEFAULT_INTERNAL_DEVICE, 60) in events
        assert ("inspect",) not in events  # 零唤醒：进 D3 后绝不调用 nvidia-smi
        assert ("reset",) not in events
        assert ctrl.is_in_switch_grace(1005.0) is True
        assert ctrl.is_in_switch_grace(1015.0) is False
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is True


def test_controller_layer2_and_layer3_escalation():
    # 未勾选 Layer 3 时不触发软复位
    with tempfile.TemporaryDirectory() as td:
        states = iter([
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
        ])
        ctrl, events, _, _ = _make_controller(td, get_dgpu_state_fn=lambda: next(states))
        ok, _ = ctrl.enter_internal_eco({"display_eco_release_shell": True, "display_eco_allow_gpu_reset": False})
        assert ok is True
        assert ("inspect",) in events
        assert any(e[0] == "release" for e in events)
        assert ("reset",) not in events

    # 勾选 Layer 3 且仍停 D0 时触发 WDDM 软复位
    with tempfile.TemporaryDirectory() as td:
        states = iter([
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            # ResetDGPU 前 30s 自然等待（每 6s 一次，共 5 次）仍为 D0
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D3", "sleeping": True},
        ])
        ctrl, events, _, sp = _make_controller(td, get_dgpu_state_fn=lambda: next(states))
        ok, msg = ctrl.enter_internal_eco({"display_eco_release_shell": True, "display_eco_allow_gpu_reset": True})
        assert ok is True
        assert "D3" in msg
        assert ("reset",) in events
        assert dec.DisplayEcoStateStore.load(path=sp)["last_dgpu_state"] == "D3"


def test_controller_restore_dual_screen_connected_vs_unplugged():
    # 外接屏在位：完整恢复双屏 + 刷新率 + 拓扑校准 + 回调
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "saved_topology_file": "dual.json",
            "saved_internal_device": dec.DEFAULT_INTERNAL_DEVICE,
            "saved_internal_hz": 240,
        }, path=sp)
        ctrl, events, _, _ = _make_controller(td)
        ok, _ = ctrl.restore_dual_screen()
        assert ok is True
        assert ("switch", "extend") in events
        assert ("set_hz", dec.DEFAULT_INTERNAL_DEVICE, 240) in events
        assert ("restore_topo", "dual.json") in events
        assert ("callback_restored",) in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is False

    # 外接屏已拔出：跳过恢复并清理状态标志
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({"auto_switched_to_internal": True}, path=sp)
        ctrl, events, _, _ = _make_controller(
            td, query_topology_fn=lambda: {"active_count": 1, "has_external_connected": False}
        )
        ok, msg = ctrl.restore_dual_screen()
        assert ok is False
        assert "断开" in msg
        assert ("switch", "extend") not in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is False


def test_power_plan_worker_switch_grace_and_auto_display_eco():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        calls = []

        class _FakeEco:
            def __init__(self):
                self.grace = False
                self.switched = False
            def is_in_switch_grace(self, now_mono=None):
                return self.grace
            def is_auto_switched_to_internal(self):
                return self.switched
            def can_auto_switch(self, now_mono=None):
                return True
            def enter_internal_eco(self, cfg, manual=False):
                calls.append(("enter", manual))
                self.switched = True
                return True, "ok"
            def restore_dual_screen(self, force=False):
                calls.append(("restore", force))
                self.switched = False
                return True, "ok"

        fake_eco = _FakeEco()
        state = {"active": "n", "idle": 700.0}
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: state["idle"],
            get_active=lambda: state["active"],
            set_active=lambda g: state.__setitem__("active", g) or True,
            write_state=lambda **kw: True,
            display_eco=fake_eco,
        )
        w.cfg = dict(
            ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            display_eco_enabled=True,
            display_eco_delay_minutes=0,
        )
        # 切入低功耗并触发自动切内屏
        assert w.tick(_dt(2026, 12, 11, 20, 0)) == "low"
        if w._display_eco_thread:
            w._display_eco_thread.join(timeout=2.0)
        assert ("enter", False) in calls

        # 伪输入屏蔽窗口内，即使 idle=0 也不得误弹回 normal
        fake_eco.grace = True
        state["idle"] = 0.0
        assert w.tick(_dt(2026, 12, 11, 20, 0)) is None
        assert state["active"] == "l"

        # 屏蔽窗结束后真实输入 idle=0，自动切回 normal 并恢复双屏
        fake_eco.grace = False
        assert w.tick(_dt(2026, 12, 11, 20, 0)) == "normal"
        if w._display_eco_thread:
            w._display_eco_thread.join(timeout=2.0)
        assert ("restore", False) in calls
        assert sp.exists() is False  # 确认全程使用 FakeEco，未触碰磁盘状态


def test_user_gpu_preferences_crud_and_cleanup():
    reg = _FakeRegOps({
        (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Weixin.exe"): "GpuPreference=1;",
        (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Gone.exe"): "GpuPreference=1;",
    })
    existing = {r"D:\Apps\Weixin.exe", r"D:\Apps\MyTool.exe"}
    exists_fn = lambda p: p in existing

    items = dec.list_user_gpu_preferences(reg_ops=reg, exists_fn=exists_fn)
    assert len(items) == 2
    assert {i["name"]: i["exists"] for i in items} == {"Weixin.exe": True, "Gone.exe": False}

    ok_win, msg_win = dec.set_user_gpu_preference(r"C:\Windows\explorer.exe", 1, reg_ops=reg, exists_fn=exists_fn)
    assert ok_win is False
    assert "系统目录" in msg_win

    ok_add, _ = dec.set_user_gpu_preference(r"D:\Apps\MyTool.exe", 1, reg_ops=reg, exists_fn=exists_fn)
    assert ok_add is True
    assert reg.store[(dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\MyTool.exe")] == "GpuPreference=1;"

    ok_dgpu, _ = dec.set_user_gpu_preference(r"D:\Apps\MyTool.exe", 2, reg_ops=reg, exists_fn=exists_fn)
    assert ok_dgpu is True
    assert reg.store[(dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\MyTool.exe")] == "GpuPreference=2;"

    removed = dec.cleanup_missing_gpu_preferences(reg_ops=reg, exists_fn=exists_fn)
    assert removed == 1
    assert (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Gone.exe") not in reg.store

    ok_del, _ = dec.delete_user_gpu_preference(r"D:\Apps\MyTool.exe", reg_ops=reg)
    assert ok_del is True
    assert (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\MyTool.exe") not in reg.store


def test_enter_internal_saves_layout_scheme_and_restore_passes_it_back():
    with tempfile.TemporaryDirectory() as td:
        restored_schemes = []
        ctrl, events, _, sp = _make_controller(
            td,
            get_active_layout_name_fn=lambda: "双屏操盘主方案",
            on_display_restored=lambda scheme="": restored_schemes.append(scheme),
        )
        ok, _ = ctrl.enter_internal_eco({"display_eco_drop_refresh_60hz": True})
        assert ok is True
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["saved_layout_scheme"] == "双屏操盘主方案"

        ok2, _ = ctrl.restore_dual_screen()
        assert ok2 is True
        assert restored_schemes == ["双屏操盘主方案"]
        assert dec.DisplayEcoStateStore.load(path=sp)["saved_layout_scheme"] == ""


def test_restore_interrupts_inflight_enter_internal_eco():
    import threading
    with tempfile.TemporaryDirectory() as td:
        entered_wait = threading.Event()
        states = [{"available": True, "state": "D0", "sleeping": False}]
        ctrl, events, _, sp = _make_controller(
            td,
            get_dgpu_state_fn=lambda: states[0],
            sleep_fn=None,  # 使用真实可中断 Event.wait
        )
        orig_wait = ctrl._wait_interruptible
        def _hook_wait(sec):
            entered_wait.set()
            return orig_wait(sec)
        ctrl._wait_interruptible = _hook_wait

        enter_result = {}
        t = threading.Thread(
            target=lambda: enter_result.setdefault(
                "res",
                ctrl.enter_internal_eco({"display_eco_release_shell": True, "display_eco_allow_gpu_reset": True}),
            ),
            daemon=True,
        )
        t.start()
        assert entered_wait.wait(timeout=2.0)

        t0 = time.monotonic()
        ok_r, _ = ctrl.restore_dual_screen()
        elapsed = time.monotonic() - t0
        t.join(timeout=2.0)

        assert ok_r is True
        assert elapsed < 2.5
        assert enter_result["res"][0] is False
        assert ("inspect",) not in events  # 被唤醒中断，未继续执行后续 Layer 2/3
        assert ("reset",) not in events
        assert ("switch", "extend") in events


def test_gpu_preference_manager_dialog_ui():
    import pytest
    if not ppm._HAS_QT:
        pytest.skip("PyQt6 not available")
    from PyQt6.QtWidgets import QApplication, QComboBox
    app = QApplication.instance() or QApplication([])

    reg = _FakeRegOps({
        (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Weixin.exe"): "GpuPreference=1;",
        (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Old.exe"): "GpuPreference=2;",
    })
    existing = {r"D:\Apps\Weixin.exe"}
    dlg = ppm.GpuPreferenceManagerDialog(
        None,
        reg_ops=reg,
        exists_fn=lambda p: p in existing,
        inspect_dgpu_fn=lambda: {"available": True, "processes": []},
    )
    try:
        assert dlg.tbl_prefs.rowCount() == 2
        assert len(dlg.findChildren(QComboBox)) == dlg.tbl_prefs.rowCount()
        assert dlg.tbl_prefs.wordWrap() is False
        assert dlg.tbl_prefs.verticalHeader().defaultSectionSize() >= 36
        # 清理无效路径 Old.exe
        dlg._on_cleanup_missing()
        assert dlg.tbl_prefs.rowCount() == 1
        assert (dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Old.exe") not in reg.store
        # 切换 Weixin.exe 偏好为独显 (2) 并校验列宽与提示
        cbo = dlg.tbl_prefs.cellWidget(0, 1)
        assert dlg.tbl_prefs.columnWidth(1) >= cbo.sizeHint().width()
        assert dlg.tbl_prefs.columnWidth(2) >= 80
        assert dlg.tbl_prefs.item(0, 3).toolTip() == r"D:\Apps\Weixin.exe"
        idx_dgpu = cbo.findData(2)
        cbo.setCurrentIndex(idx_dgpu)
        assert reg.store[(dec._USER_GPU_PREFS_SUBKEY, r"D:\Apps\Weixin.exe")] == "GpuPreference=2;"
        # 移除选中项
        dlg.tbl_prefs.selectRow(0)
        dlg._on_remove_selected()
        assert dlg.tbl_prefs.rowCount() == 0
    finally:
        dlg.close()
        dlg.deleteLater()
        app.processEvents()


def test_clean_env_strips_pyinstaller_meipass_and_mei_path():
    temp_root = r"C:\Users\Johnson\AppData\Local\Temp"
    custom_unpack = r"D:\Sandbox\custom_unpack_runtime"
    dirty = {
        "TEMP": temp_root,
        "TMP": temp_root,
        "_MEIPASS2": rf"{temp_root}\_MEI994562",
        "_PYI_APPLICATION_HOME_DIR": rf"{temp_root}\_MEI994562",
        "_PYI_ARCHIVE_FILE": r"D:\App\manage_window_layout.exe",
        "PYTHONHOME": rf"{temp_root}\_MEI994562",
        "PYTHONPATH": rf"{temp_root}\_MEI994562;D:\MyPyLibs",
        "QT_PLUGIN_PATH": r"D:\Qt\plugins",
        "NUITKA_ONEFILE_PARENT": "12345",
        "NUITKA_ONEFILE_BINARY": r"D:\App\ATS_Terminal_Nuitka.exe",
        "PATH": ";".join([
            rf"{temp_root}\_MEI994562",
            rf"{temp_root}\onefile_8821_1234\bin",
            rf"{temp_root}\custom_nuitka_app",
            custom_unpack,
            r"D:\Tools\app_meitu\bin",
            r"C:\Windows\System32",
        ]),
        "WINDIR": r"C:\Windows",
    }
    clean = dec._clean_env_for_external_launch(dirty, unpack_dirs=[custom_unpack])
    assert "_MEIPASS2" not in clean
    assert "_PYI_APPLICATION_HOME_DIR" not in clean
    assert "_PYI_ARCHIVE_FILE" not in clean
    assert "PYTHONHOME" not in clean
    assert "NUITKA_ONEFILE_PARENT" not in clean
    assert "NUITKA_ONEFILE_BINARY" not in clean
    # 混合变量仅剔除临时解压段，保留用户合法路径
    assert clean["PYTHONPATH"] == r"D:\MyPyLibs"
    assert clean["QT_PLUGIN_PATH"] == r"D:\Qt\plugins"
    assert clean["WINDIR"] == r"C:\Windows"
    # PATH 精准剔除 PyInstaller/Nuitka/动态解压目录，保留含 _mei 子串的普通目录
    assert "_MEI994562" not in clean["PATH"]
    assert "onefile_8821_1234" not in clean["PATH"]
    assert "custom_nuitka_app" not in clean["PATH"]
    assert custom_unpack not in clean["PATH"]
    assert r"D:\Tools\app_meitu\bin" in clean["PATH"]
    assert r"C:\Windows\System32" in clean["PATH"]


def test_layer3_polls_until_d3_and_logs_success():
    with tempfile.TemporaryDirectory() as td:
        inspect_calls = []
        states = iter([
            {"available": True, "state": "D0", "sleeping": False},  # Layer 1 后
            {"available": True, "state": "D0", "sleeping": False},  # Layer 2 后
            # ResetDGPU 前 30s 自然等待（每 6s 一次，共 5 次）仍为 D0
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},  # Layer 3 第 1 次 (6s)
            {"available": True, "state": "D0", "sleeping": False},  # Layer 3 第 2 次 (8s)
            {"available": True, "state": "D3", "sleeping": True},   # Layer 3 第 3 次 (10s)
        ])

        def _inspect():
            inspect_calls.append(1)
            return {"available": True, "processes": ["SearchHost.exe(123)"]}

        ctrl, events, logs, sp = _make_controller(
            td,
            get_dgpu_state_fn=lambda: next(states),
            inspect_dgpu_fn=_inspect,
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_release_shell": True,
            "display_eco_allow_gpu_reset": True,
        })
        assert ok is True
        assert "D3" in msg
        assert ("reset",) in events
        # 仅在 Layer 2 调用过 1 次 inspect，复位后进入 D3 不再调用 nvidia-smi（零唤醒）
        assert len(inspect_calls) == 1
        assert any("WDDM 软复位完成" in line and "D3" in line and "10s" in line for line in logs)
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["last_dgpu_state"] == "D3"
        assert st["last_dgpu_holders"] == []


def test_layer3_still_d0_logs_culprit_processes_and_saves_state():
    with tempfile.TemporaryDirectory() as td:
        inspect_calls = []

        def _inspect():
            inspect_calls.append(1)
            if len(inspect_calls) == 1:
                return {"available": True, "processes": ["SearchHost.exe(123)"]}
            return {
                "available": True,
                "gpu_summary": "RTX 4060, P8, 5.65 W",
                "processes": ["Antigravity.exe(41200)", "WindowsTerminal.exe(12076)"],
            }

        ctrl, events, logs, sp = _make_controller(
            td,
            get_dgpu_state_fn=lambda: {"available": True, "state": "D0", "sleeping": False},
            inspect_dgpu_fn=_inspect,
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_release_shell": True,
            "display_eco_allow_gpu_reset": True,
        })
        assert ok is True
        assert "D0" in msg
        assert ("reset",) in events
        assert any(
            "仍停留在 D0" in line and "Antigravity.exe(41200)" in line and "WindowsTerminal.exe(12076)" in line
            for line in logs
        )
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["last_dgpu_state"] == "D0"
        assert st["last_dgpu_holders"] == ["Antigravity.exe(41200)", "WindowsTerminal.exe(12076)"]
        assert st["last_dgpu_checked_at"] > 0


def test_pin_apps_skips_ephemeral_unpack_and_dedups_short_path():
    temp_root = r"C:\Users\Johnson\AppData\Local\Temp"
    mei_exe = rf"{temp_root}\_MEI12345\helper.exe"
    onefile_exe = rf"{temp_root}\onefile_999_123\app.exe"
    cached_nuitka_exe = rf"{temp_root}\ATS_Nuitka\ATS_Terminal_Nuitka.exe"
    short_nuitka_exe = rf"{temp_root}\ATS_NU~1\ATS_Terminal_Nuitka.exe"
    reg = _FakeRegOps()

    def _fake_canon(p):
        if "ATS_NU~1" in str(p):
            return cached_nuitka_exe
        return str(p)

    with mock.patch.dict("os.environ", {"TEMP": temp_root, "TMP": temp_root}), \
         mock.patch.object(dec, "_canonicalize_exe_path", side_effect=_fake_canon):
        res = dec.pin_apps_to_igpu(
            [mei_exe, onefile_exe, short_nuitka_exe, cached_nuitka_exe],
            include_running_defaults=False,
            include_dgpu_processes=False,
            reg_ops=reg,
            exists_fn=lambda p: True,
        )
    assert res["pinned"] == [cached_nuitka_exe]
    assert len(reg.store) == 1
    assert (dec._USER_GPU_PREFS_SUBKEY, cached_nuitka_exe) in reg.store


def test_rdp_session_skips_auto_switch_and_preserves_restore_flag():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "last_dgpu_state": "D3",
        }, path=sp)
        in_rdp = [True]
        ctrl, events, logs, _ = _make_controller(
            td,
            is_remote_session_fn=lambda: in_rdp[0],
        )
        ok_enter, msg_enter = ctrl.enter_internal_eco({}, manual=False)
        assert ok_enter is False
        assert "RDP" in msg_enter
        assert ("switch", "internal") not in events

        ok_rest, msg_rest = ctrl.restore_dual_screen(force=False)
        assert ok_rest is False
        assert "rdp" in msg_rest.lower()
        assert ("switch", "extend") not in events
        # 连续重复调用只记录一次日志，防止每 5s 刷屏
        ok_rest2, _ = ctrl.restore_dual_screen(force=False)
        assert ok_rest2 is False
        assert sum(1 for line in logs if "rdp" in line.lower()) == 1
        # RDP 暂缓恢复绝不能清除 auto_switched_to_internal 标记
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is True

        # 切回本地桌面后立即顺利恢复双屏并清除标记
        in_rdp[0] = False
        ok_local, _ = ctrl.restore_dual_screen(force=False)
        assert ok_local is True
        assert ("switch", "extend") in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is False


def test_register_reset_dgpu_task_uses_headless_conhost():
    captured = {}

    def _fake_elevate(exe, params):
        captured["exe"] = exe
        captured["params"] = params
        return 42

    inst_id = r"PCI\VEN_10DE&DEV_28E0&SUBSYS_3C5117AA&REV_A1\4&D0BDF66&0&0009"
    ok, msg = dec.register_reset_dgpu_task(instance_id=inst_id, elevate_fn=_fake_elevate)
    assert ok is True
    assert captured["exe"] == "schtasks.exe"
    assert "conhost.exe --headless pnputil.exe /restart-device" in captured["params"]
    assert "conhost --headless" in msg


def test_auto_turn_off_monitor_only_on_auto_non_rdp_eco():
    # 1. 自动闲置切内屏 + 默认开启 -> 自动熄屏
    with tempfile.TemporaryDirectory() as td:
        ctrl, events, logs, _ = _make_controller(td)
        ok, _ = ctrl.enter_internal_eco({"display_eco_turn_off_screen": True}, manual=False)
        assert ok is True
        assert ("screen_off",) in events
        assert any("已自动关闭显示器背光" in line for line in logs)

    # 2. 手动测试 (manual=True) -> 不黑屏
    with tempfile.TemporaryDirectory() as td:
        ctrl, events, _, _ = _make_controller(td)
        ok, _ = ctrl.enter_internal_eco({"display_eco_turn_off_screen": True}, manual=True)
        assert ok is True
        assert ("screen_off",) not in events

    # 3. 显式关闭开关 -> 不熄屏
    with tempfile.TemporaryDirectory() as td:
        ctrl, events, _, _ = _make_controller(td)
        ok, _ = ctrl.enter_internal_eco({"display_eco_turn_off_screen": False}, manual=False)
        assert ok is True
        assert ("screen_off",) not in events


def test_restore_dual_screen_wakes_d3_dgpu_on_local_console():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "last_dgpu_state": "D3",
            "saved_internal_device": dec.DEFAULT_INTERNAL_DEVICE,
            "saved_internal_hz": 240,
        }, path=sp)
        topo_seq = iter([
            {"active_count": 1, "has_external_connected": False},  # D3 休眠时读不到外接屏
            {"active_count": 2, "has_external_connected": True},   # 唤醒并 extend 后复检成功
        ])
        ctrl, events, _, _ = _make_controller(
            td,
            is_remote_session_fn=lambda: False,
            query_topology_fn=lambda: next(topo_seq, {"active_count": 2, "has_external_connected": True}),
        )
        ok, _ = ctrl.restore_dual_screen(force=False)
        assert ok is True
        assert ("switch", "extend") in events
        assert ("set_hz", dec.DEFAULT_INTERNAL_DEVICE, 240) in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is False


def test_disconnected_rdp_session_releases_dgpu_without_losing_restore_flag():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "last_dgpu_state": "D0",
        }, path=sp)
        ctrl, events, logs, _ = _make_controller(
            td,
            get_session_state_fn=lambda: "disconnected",
            get_dgpu_state_fn=lambda: {"available": True, "state": "D0", "sleeping": False},
            inspect_dgpu_fn=lambda: events.append(("inspect",)) or {"available": True, "processes": ["explorer.exe(100)"]},
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_release_shell": True,
            "display_eco_restart_explorer": True,
            "display_eco_allow_gpu_reset": True,
        }, manual=False)
        assert ok is True
        assert "跳过" in msg
        assert ("switch", "internal") not in events  # 不改动物理显示拓扑
        assert ("inspect",) not in events  # 零唤醒，不调 nvidia-smi
        assert not any(e[0] == "release" for e in events)  # 禁止在 Disc 态重启 explorer.exe
        assert ("reset",) not in events  # 禁止反复软复位推高 NVDisplay.Container 与中断
        assert ("screen_off",) in events
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["auto_switched_to_internal"] is True  # 保留原恢复标记
        assert st["last_dgpu_state"] == "D0"
        assert st["last_action"] == "skipped_dgpu_reset_disconnected"
        assert any("DXGI 默认首选独显" in line for line in logs)


def test_restore_deferred_during_disconnected_transition_then_recovers_on_local_login():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "last_dgpu_state": "D3",
        }, path=sp)
        sess = ["disconnected"]
        ctrl, events, logs, _ = _make_controller(
            td,
            get_session_state_fn=lambda: sess[0],
        )
        ok1, msg1 = ctrl.restore_dual_screen(force=False)
        assert ok1 is False
        assert "disconnected" in msg1
        assert ("switch", "extend") not in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is True

        sess[0] = "local_active"
        ok2, _ = ctrl.restore_dual_screen(force=False)
        assert ok2 is True
        assert ("switch", "extend") in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is False


def test_restore_verifies_post_topology_and_retries_once_after_d3_wake():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "last_dgpu_state": "D3",
        }, path=sp)
        topo_seq = iter([
            {"active_count": 1, "has_external_connected": False},  # 初始 D3 遮蔽
            {"active_count": 1, "has_external_connected": True},   # 首次 extend 后尚未点亮第二屏
            {"active_count": 2, "has_external_connected": True},   # 重试后点亮成功
        ])
        ctrl, events, _, _ = _make_controller(
            td,
            get_session_state_fn=lambda: "local_active",
            query_topology_fn=lambda: next(topo_seq, {"active_count": 2, "has_external_connected": True}),
        )
        ok, _ = ctrl.restore_dual_screen(force=False)
        assert ok is True
        assert sum(1 for e in events if e == ("switch", "extend")) == 2
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is False


def test_power_plan_worker_respects_display_eco_auto_restore_disabled():
    calls = []

    class _FakeEco:
        def __init__(self):
            self.switched = True

        def is_in_switch_grace(self, now_mono=None):
            return False

        def is_in_remote_session(self):
            return False

        def is_local_active_session(self):
            return True

        def is_auto_switched_to_internal(self):
            return self.switched

        def can_auto_switch(self, now_mono=None):
            return False

        def restore_dual_screen(self, force=False):
            calls.append(("restore", force))
            self.switched = False
            return True, "ok"

    fake_eco = _FakeEco()
    state = {"active": "l", "idle": 0.0}
    w = ppm.PowerPlanWorker(
        None,
        get_idle=lambda: state["idle"],
        get_active=lambda: state["active"],
        set_active=lambda g: state.__setitem__("active", g) or True,
        write_state=lambda **kw: True,
        display_eco=fake_eco,
    )
    w.cfg = dict(
        ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
        enabled=True,
        normal_guid="n",
        low_guid="l",
        display_eco_enabled=True,
        display_eco_auto_restore=False,
    )
    # 唤醒时切回常规电源计划，但不自动恢复双屏
    assert w.tick(_dt(2026, 12, 29, 17, 45)) == "normal"
    if w._display_eco_thread:
        w._display_eco_thread.join(timeout=2.0)
    assert calls == []
    assert fake_eco.switched is True

    # 手动右键/按钮恢复依然可用
    assert w.trigger_restore_dual_screen(force=True) is True
    if w._display_eco_thread:
        w._display_eco_thread.join(timeout=2.0)
    assert calls == [("restore", True)]
    assert fake_eco.switched is False


def test_layer3_polls_up_to_60s_and_catches_late_d3():
    with tempfile.TemporaryDirectory() as td:
        slept = []
        calls = {"n": 0}

        def _fake_dgpu():
            calls["n"] += 1
            # 前期（含 16s 之后）仍为 D0，直到 ~45s 后驱动收尾才进入 D3
            elapsed_after_reset = sum(slept[2:]) if len(slept) > 2 else 0.0
            st = "D3" if elapsed_after_reset >= 75.0 else "D0"  # 含 ResetDGPU 前 30s 自然等待
            return {"available": True, "state": st, "sleeping": st == "D3"}

        ctrl, events, logs, sp = _make_controller(
            td,
            get_dgpu_state_fn=_fake_dgpu,
            inspect_dgpu_fn=lambda: {"available": True, "processes": ["SearchHost.exe(1)"]},
            sleep_fn=slept.append,
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_release_shell": True,
            "display_eco_allow_gpu_reset": True,
        })
        assert ok is True
        assert "D3" in msg
        assert ("reset",) in events
        assert any("进入 D3" in line and "46s" in line for line in logs)
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["last_dgpu_state"] == "D3"
        assert st["last_dgpu_holders"] == []


def test_post_reset_releases_regrabbed_shell_holders_to_reach_d3():
    """本地控制台态下（DXGI[0] 为核显），ResetDGPU 后 TextInputHost/explorer 重占独显，自动二次释放后进 D3。"""
    with tempfile.TemporaryDirectory() as td:
        released = []
        dgpu_state = {"state": "D0"}
        inspect_calls = {"n": 0}

        def _inspect():
            inspect_calls["n"] += 1
            if inspect_calls["n"] == 1:
                return {"available": True, "processes": ["ShellExperienceHost.exe(83116)"]}
            return {
                "available": True,
                "gpu_summary": "RTX 4060, P8, 3.43 W",
                "processes": ["TextInputHost.exe(12048)", "explorer.exe(96948)"],
            }

        def _release(procs, allow_restart_explorer=False):
            released.append((list(procs), allow_restart_explorer))
            if len(released) == 2:
                dgpu_state["state"] = "D3"
                return {"killed": ["textinputhost.exe(12048)"], "explorer_restarted": True, "skipped_user_apps": []}
            return {"killed": ["shellexperiencehost.exe(83116)"], "explorer_restarted": False, "skipped_user_apps": []}

        ctrl, events, logs, sp = _make_controller(
            td,
            get_session_state_fn=lambda: "local_active",
            get_dgpu_state_fn=lambda: {"available": True, "state": dgpu_state["state"], "sleeping": dgpu_state["state"] == "D3"},
            inspect_dgpu_fn=_inspect,
            release_shell_fn=_release,
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_release_shell": True,
            "display_eco_restart_explorer": True,
            "display_eco_allow_gpu_reset": True,
        })
        assert ok is True
        assert "D3" in msg
        assert ("reset",) in events
        assert len(released) == 2
        assert released[1][0] == ["TextInputHost.exe(12048)", "explorer.exe(96948)"]
        assert released[1][1] is True
        assert any("二次释放" in line and "D3" in line for line in logs)
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["last_dgpu_state"] == "D3"
        assert st["last_dgpu_holders"] == []


def test_post_reset_skips_second_release_when_user_app_holds_d0():
    with tempfile.TemporaryDirectory() as td:
        released = []
        inspect_calls = {"n": 0}

        def _inspect():
            inspect_calls["n"] += 1
            if inspect_calls["n"] == 1:
                return {"available": True, "processes": ["SearchHost.exe(1)"]}
            return {"available": True, "processes": ["TextInputHost.exe(2)", "Weixin.exe(3)"]}

        ctrl, events, logs, sp = _make_controller(
            td,
            get_session_state_fn=lambda: "local_active",
            get_dgpu_state_fn=lambda: {"available": True, "state": "D0", "sleeping": False},
            inspect_dgpu_fn=_inspect,
            release_shell_fn=lambda procs, allow_restart_explorer=False: released.append(procs) or {"killed": [], "explorer_restarted": False},
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_release_shell": True,
            "display_eco_restart_explorer": True,
            "display_eco_allow_gpu_reset": True,
        })
        assert ok is True
        assert "D0" in msg
        # 有用户软件 Weixin.exe 时绝不二次释放
        assert len(released) == 1


def test_disconnected_worker_does_not_loop_retry_when_dgpu_stuck_d0():
    now = {"t": 1000.0}
    calls = []

    class _FakeEco:
        def is_in_switch_grace(self, now_mono=None): return False
        def is_in_remote_session(self): return False
        def is_local_active_session(self): return False
        def get_session_state(self): return "disconnected"
        def is_auto_switched_to_internal(self): return True
        def can_auto_switch(self, now_mono=None): return True
        def _get_dgpu_state(self): return {"available": True, "state": "D0"}
        def enter_internal_eco(self, cfg, manual=False):
            calls.append(now["t"])
            return True, "ok"

    w = ppm.PowerPlanWorker(
        None,
        get_idle=lambda: 999.0,
        get_active=lambda: "l",
        set_active=lambda g: True,
        write_state=lambda **kw: True,
        display_eco=_FakeEco(),
    )
    w.cfg = dict(
        ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
        enabled=True,
        normal_guid="n",
        low_guid="l",
        display_eco_enabled=True,
        display_eco_delay_minutes=0,
    )
    night = _dt(2026, 12, 30, 0, 40)
    with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
        w.tick(night)
        if w._display_eco_thread: w._display_eco_thread.join(timeout=2.0)
        assert len(calls) == 1
        # RDP 断开态不再循环重试 ResetDGPU
        for t in (1185.0, 1370.0, 1600.0):
            now["t"] = t
            w.tick(night)
        assert len(calls) == 1


def test_return_console_task_scripts_safe_and_acl():
    inner = dec.build_return_console_inner_ps_script()
    assert "Active|运行中|活动" in inner
    assert "Disc|断开|已断开" in inner
    assert "tscon.exe" in inner
    assert "/dest:console" in inner

    reg_ps = dec.build_register_return_console_ps_script(user_sid="S-1-5-21-1001")
    assert dec.RETURN_CONSOLE_TASK_NAME in reg_ps
    assert "-UserId 'SYSTEM'" in reg_ps
    assert "-LogonType ServiceAccount" in reg_ps
    assert "conhost.exe" in reg_ps
    assert "--headless" in reg_ps
    assert "(A;;GRGX;;;$userSid)" in reg_ps
    assert "S-1-5-21-1001" in reg_ps


def test_disconnected_return_console_transitions_locks_and_reaches_d3():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "saved_topology_file": "dual.json",
            "saved_layout_scheme": "tdx_ths_position6400_Left",
            "last_dgpu_state": "D0",
        }, path=sp)
        events = []
        sess = ["disconnected"]
        dgpu_state = ["D0"]

        def _run_rc():
            events.append(("run_return_console",))
            sess[0] = "local_active"
            return True, "ok"

        ctrl = dec.DisplayEcoController(
            state_path=sp,
            query_topology_fn=lambda: {"active_count": 1, "has_external_connected": True},
            switch_topology_fn=lambda mode: events.append(("switch", mode)) or (True, "ok"),
            get_dgpu_state_fn=lambda: {"available": True, "state": dgpu_state[0], "sleeping": dgpu_state[0] == "D3"},
            inspect_dgpu_fn=lambda: {"available": True, "processes": ["TextInputHost.exe(1)"]},
            release_shell_fn=lambda procs, allow_restart_explorer=False: (
                events.append(("release", list(procs), allow_restart_explorer))
                or dgpu_state.__setitem__(0, "D3")
                or {"killed": ["textinputhost.exe(1)"], "explorer_restarted": False, "skipped_user_apps": []}
            ),
            is_task_registered_fn=lambda: True,
            run_reset_task_fn=lambda: events.append(("reset",)) or (True, "ok"),
            is_return_console_registered_fn=lambda: True,
            run_return_console_fn=_run_rc,
            lock_workstation_fn=lambda: events.append(("lock",)) or True,
            is_admin_fn=lambda: False,
            get_session_state_fn=lambda: sess[0],
            turn_off_monitor_fn=lambda: events.append(("screen_off",)) or True,
            sleep_fn=lambda s: None,
            monotonic_fn=lambda: 100.0,
            on_log=lambda m: events.append(("log", m)),
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_return_console": True,
            "display_eco_release_shell": True,
            "display_eco_restart_explorer": True,
            "display_eco_allow_gpu_reset": True,
        }, manual=False)
        assert ok is True
        assert "D3" in msg
        # 必须先锁屏 -> 触发 tscon -> 再锁屏 -> 在 AMD 核显下释放进 D3 -> 熄屏
        idx_lock1 = events.index(("lock",))
        idx_rc = events.index(("run_return_console",))
        idx_rel = next(i for i, e in enumerate(events) if e[0] == "release")
        assert idx_lock1 < idx_rc < idx_rel
        assert events.count(("lock",)) >= 2
        assert ("switch", "internal") not in events  # 单屏下直接释放不重复切屏
        assert ("screen_off",) in events
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["auto_switched_to_internal"] is True
        assert st["saved_topology_file"] == "dual.json"
        assert st["saved_layout_scheme"] == "tdx_ths_position6400_Left"
        assert st["last_dgpu_state"] == "D3"


def test_disconnected_return_console_timeout_safely_skips_reset():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        events = []
        ctrl = dec.DisplayEcoController(
            state_path=sp,
            query_topology_fn=lambda: {"active_count": 1, "has_external_connected": True},
            switch_topology_fn=lambda mode: events.append(("switch", mode)) or (True, "ok"),
            get_dgpu_state_fn=lambda: {"available": True, "state": "D0", "sleeping": False},
            inspect_dgpu_fn=lambda: events.append(("inspect",)) or {"available": True, "processes": []},
            release_shell_fn=lambda procs, allow_restart_explorer=False: events.append(("release",)) or {},
            is_task_registered_fn=lambda: True,
            run_reset_task_fn=lambda: events.append(("reset",)) or (True, "ok"),
            is_return_console_registered_fn=lambda: True,
            run_return_console_fn=lambda: events.append(("run_return_console",)) or (True, "ok"),
            lock_workstation_fn=lambda: events.append(("lock",)) or True,
            is_admin_fn=lambda: False,
            get_session_state_fn=lambda: "disconnected",
            turn_off_monitor_fn=lambda: events.append(("screen_off",)) or True,
            sleep_fn=lambda s: None,
            monotonic_fn=lambda: 100.0,
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_return_console": True,
            "display_eco_release_shell": True,
            "display_eco_restart_explorer": True,
            "display_eco_allow_gpu_reset": True,
        }, manual=False)
        assert ok is True
        assert "跳过" in msg
        assert ("run_return_console",) in events
        assert ("inspect",) not in events
        assert ("release",) not in events
        assert ("reset",) not in events


def test_restore_deferred_while_workstation_locked_then_recovers_on_unlock():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        dec.DisplayEcoStateStore.save({
            "auto_switched_to_internal": True,
            "last_dgpu_state": "D3",
        }, path=sp)
        locked = [True]
        events = []
        logs = []
        ctrl = dec.DisplayEcoController(
            state_path=sp,
            query_topology_fn=lambda: {"active_count": 2, "has_external_connected": True},
            switch_topology_fn=lambda mode: events.append(("switch", mode)) or (True, "ok"),
            get_session_state_fn=lambda: "local_active",
            is_workstation_locked_fn=lambda: locked[0],
            sleep_fn=lambda s: None,
            on_log=logs.append,
        )
        ok1, msg1 = ctrl.restore_dual_screen(force=False)
        assert ok1 is False
        assert "锁屏态" in msg1
        assert ("switch", "extend") not in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is True
        assert any("锁屏态" in line for line in logs)

        locked[0] = False
        ok2, _ = ctrl.restore_dual_screen(force=False)
        assert ok2 is True
        assert ("switch", "extend") in events
        assert dec.DisplayEcoStateStore.load(path=sp)["auto_switched_to_internal"] is False


def test_worker_does_not_restore_dual_screen_on_build_guard_or_lock_or_grace():
    calls = []
    state = {"build": "pyinstaller.exe", "locked": False, "grace": False}

    class _FakeEco:
        _rdp_restore_deferred_logged = False
        def is_in_switch_grace(self, now_mono=None): return state["grace"]
        def is_in_remote_session(self): return False
        def is_local_active_session(self): return True
        def is_workstation_locked(self): return state["locked"]
        def is_auto_switched_to_internal(self): return True
        def can_auto_switch(self, now_mono=None): return False
        def restore_dual_screen(self, force=False):
            calls.append(force)
            return True, "ok"

    idle_val = {"v": 999.0}
    w = ppm.PowerPlanWorker(
        None,
        get_idle=lambda: idle_val["v"],
        get_active=lambda: "l",
        set_active=lambda g: True,
        write_state=lambda **kw: True,
        display_eco=_FakeEco(),
        detect_build_proc=lambda: state["build"],
    )
    w.cfg = dict(
        ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
        enabled=True,
        normal_guid="n",
        low_guid="l",
        display_eco_enabled=True,
        display_eco_auto_restore=True,
    )
    night = _dt(2026, 12, 30, 1, 31)
    # 1. 编译守卫触发 normal -> 绝不恢复双屏
    assert w.tick(night) == "normal"
    if w._display_eco_thread: w._display_eco_thread.join(timeout=2.0)
    assert calls == []

    # 2. 非编译态但处于 grace 窗口且有输入 -> 绝不恢复双屏
    state["build"] = None
    idle_val["v"] = 0.0
    state["grace"] = True
    w.tick(night)
    if w._display_eco_thread: w._display_eco_thread.join(timeout=2.0)
    assert calls == []

    # 3. 锁屏态下（即便有输入或状态变化）-> 绝不主动触发切屏（仅走真实解锁后恢复）
    state["grace"] = False
    state["locked"] = True
    _FakeEco._rdp_restore_deferred_logged = True
    w.tick(night)
    if w._display_eco_thread: w._display_eco_thread.join(timeout=2.0)
    assert calls == []

    # 4. 无编译守卫 + 无 grace + 真正解锁并本机操作 -> 正常恢复双屏
    state["locked"] = False
    w.tick(night)
    if w._display_eco_thread: w._display_eco_thread.join(timeout=2.0)
    assert calls == [False]


def test_reset_dgpu_precheck_blocks_active_holders_and_d3():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"

        def _run_case(dgpu_state, procs, *, release_shell):
            resets = []
            logs = []
            ctrl = dec.DisplayEcoController(
                state_path=sp,
                query_topology_fn=lambda: {"active_count": 2, "has_external_connected": True},
                switch_topology_fn=lambda mode: (True, "ok"),
                save_topology_fn=lambda: (True, "topo.json"),
                get_dgpu_state_fn=lambda: {"available": True, "state": dgpu_state, "sleeping": dgpu_state == "D3"},
                inspect_dgpu_fn=lambda: {"available": True, "processes": list(procs)},
                release_shell_fn=lambda p, allow_restart_explorer=False: {"killed": [], "explorer_restarted": False},
                is_task_registered_fn=lambda: True,
                run_reset_task_fn=lambda: resets.append(1) or (True, "ok"),
                is_admin_fn=lambda: False,
                get_session_state_fn=lambda: "local_active",
                is_workstation_locked_fn=lambda: False,
                turn_off_monitor_fn=lambda: True,
                sleep_fn=lambda s: None,
                monotonic_fn=lambda: 100.0,
                on_log=logs.append,
            )
            ok, msg = ctrl.enter_internal_eco({
                "display_eco_release_shell": release_shell,
                "display_eco_allow_gpu_reset": True,
                "display_eco_restart_explorer": False,
                "display_eco_turn_off_screen": False,
            }, manual=False)
            return ok, msg, resets, logs

        # 1. 仍停 D0（即使关闭外壳释放或有常驻软件占用）-> 记录占用并正常执行 ResetDGPU
        ok1, _msg1, r1, logs1 = _run_case("D0", ["SearchHost.exe(123)"], release_shell=False)
        assert r1 == [1]
        assert any("SearchHost.exe(123)" in l and "继续执行 ResetDGPU" in l for l in logs1)

        # 2. 仍停 D0 且有 Antigravity.exe 等占用 -> 记录占用并正常执行 ResetDGPU
        ok2, _msg2, r2, logs2 = _run_case("D0", ["Antigravity.exe(17808)"], release_shell=True)
        assert r2 == [1]
        assert any("Antigravity.exe(17808)" in l and "继续执行 ResetDGPU" in l for l in logs2)

        # 3. 零唤醒复查已是 D3（即便仍有占位列表）-> 保守跳过 ResetDGPU 并返回成功
        ok3, _msg3, r3, _ = _run_case("D3", ["Antigravity.exe(17808)"], release_shell=False)
        assert ok3 is True and r3 == []

        # 4. 确为 D0 且零活跃进程占用 -> 正常触发 ResetDGPU
        ok4, _msg4, r4, _ = _run_case("D0", [], release_shell=False)
        assert r4 == [1]


def test_post_reset_dgpu_triggers_delayed_silent_dwm_refresh():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "eco_state.json"
        events = []
        states = iter([
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            # ResetDGPU 前 30s 自然等待（每 6s 一次，共 5 次）仍为 D0
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D0", "sleeping": False},
            {"available": True, "state": "D3", "sleeping": True},
        ])
        ctrl = dec.DisplayEcoController(
            state_path=sp,
            query_topology_fn=lambda: {"active_count": 2, "has_external_connected": True},
            switch_topology_fn=lambda mode: (True, "ok"),
            save_topology_fn=lambda: (True, "topo.json"),
            get_dgpu_state_fn=lambda: next(states),
            inspect_dgpu_fn=lambda: {"available": True, "processes": []},
            release_shell_fn=lambda p, allow_restart_explorer=False: {"killed": [], "explorer_restarted": False},
            is_task_registered_fn=lambda: True,
            run_reset_task_fn=lambda: events.append("reset") or (True, "ok"),
            post_reset_dwm_refresh_fn=lambda: events.append("dwm_refresh") or (True, "ok"),
            on_dwm_restarted=lambda ts: events.append(("hook", ts)),
            is_admin_fn=lambda: False,
            get_session_state_fn=lambda: "local_active",
            is_workstation_locked_fn=lambda: False,
            turn_off_monitor_fn=lambda: events.append("screen_off") or True,
            sleep_fn=lambda s: events.append(("sleep", s)),
            monotonic_fn=lambda: 100.0,
        )
        ok, msg = ctrl.enter_internal_eco({
            "display_eco_release_shell": False,
            "display_eco_allow_gpu_reset": True,
            "dwm_auto_restart_enabled": True,
            "display_eco_turn_off_screen": True,
        }, manual=False)
        assert ok is True and "D3" in msg
        assert "reset" in events
        assert ("hook", 100.0) in events
        assert "dwm_refresh" in events
        assert events.index(("hook", 100.0)) < events.index("dwm_refresh")
        assert events.index("dwm_refresh") < (len(events) - 1 - events[::-1].index("screen_off"))


def test_single_external_only_switches_internal_and_restores_external():
    with tempfile.TemporaryDirectory() as td:
        topo_now = {
            "active_count": 1,
            "has_external_connected": True,
            "internal_active": False,
            "external_active": True,
        }
        ctrl, events, _, sp = _make_controller(td, query_topology_fn=lambda: dict(topo_now))
        ok, msg = ctrl.enter_internal_eco({"display_eco_drop_refresh_60hz": False}, manual=False)
        assert ok is True
        assert "D3" in msg
        assert ("save_topo",) in events
        assert ("switch", "internal") in events
        assert ("reset",) not in events
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["auto_switched_to_internal"] is True
        assert st["saved_restore_mode"] == "external"
        assert st["saved_active_count"] == 1

        events.clear()
        ok_r, msg_r = ctrl.restore_dual_screen()
        assert ok_r is True
        assert "仅外屏" in msg_r
        assert ("switch", "external") in events
        assert ("switch", "extend") not in events
        assert any(e[0] == "restore_topo" for e in events)
        assert ("callback_restored",) in events
        st_after = dec.DisplayEcoStateStore.load(path=sp)
        assert st_after["auto_switched_to_internal"] is False
        assert st_after["saved_restore_mode"] == ""


def test_multi_external_without_internal_restores_external_with_topology():
    with tempfile.TemporaryDirectory() as td:
        topo_now = {
            "active_count": 2,
            "has_external_connected": True,
            "internal_active": False,
            "external_active": True,
        }
        ctrl, events, _, sp = _make_controller(td, query_topology_fn=lambda: dict(topo_now))
        ok, _ = ctrl.enter_internal_eco({"display_eco_drop_refresh_60hz": False}, manual=False)
        assert ok is True
        assert ("save_topo",) in events
        assert ("switch", "internal") in events
        st = dec.DisplayEcoStateStore.load(path=sp)
        assert st["saved_restore_mode"] == "external"
        assert st["saved_active_count"] == 2

        events.clear()
        ok_r, _ = ctrl.restore_dual_screen()
        assert ok_r is True
        assert ("switch", "external") in events
        assert ("switch", "extend") not in events
        assert any(e[0] == "restore_topo" for e in events)
        assert ("callback_restored",) in events
