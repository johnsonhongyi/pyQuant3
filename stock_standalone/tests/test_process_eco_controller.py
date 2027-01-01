# -*- coding: utf-8 -*-
import datetime
import tempfile
from pathlib import Path

import webTools.window_manager.power_plan_manager as ppm
import webTools.window_manager.process_eco_controller as pec


def _dt(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi)


def test_process_eco_enter_sweep_and_restore_lifecycle():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "process_eco_state.json"
        applied = []
        restored = []
        logs = []

        procs = [
            {"pid": 1001, "name": "TdxW.exe", "exe": r"D:\Tdx\TdxW.exe", "create_time": 100.0},
            {"pid": 1002, "name": "hexin.exe", "exe": r"D:\THS\hexin.exe", "create_time": 101.0},
            {"pid": 1003, "name": "mainfree.exe", "exe": r"D:\EM\mainfree.exe", "create_time": 102.0},
            {"pid": 1004, "name": "Antigravity.exe", "exe": r"D:\AG\Antigravity.exe", "create_time": 103.0},
            {"pid": 1005, "name": "custom_keep.exe", "exe": r"D:\Keep\custom_keep.exe", "create_time": 104.0},
            {"pid": 1007, "name": "ProcessLasso.exe", "exe": r"D:\PL\ProcessLasso.exe", "create_time": 105.0},
            # 以下均必须被严格保护
            {"pid": 2001, "name": "explorer.exe", "exe": r"C:\Windows\explorer.exe", "create_time": 50.0},
            {"pid": 2002, "name": "svchost.exe", "exe": r"C:\Windows\System32\svchost.exe", "create_time": 51.0},
            {"pid": 2003, "name": "manage_window_layout.exe", "exe": r"D:\App\manage_window_layout.exe", "create_time": 52.0},
            {"pid": 2004, "name": "ProcessGovernor.exe", "exe": r"D:\PL\ProcessGovernor.exe", "create_time": 53.0},
            {"pid": 9999, "name": "self.exe", "exe": r"D:\Self\self.exe", "create_time": 54.0},
        ]
        ct_map = {p["pid"]: p["create_time"] for p in procs}

        ctrl = pec.ProcessEcoController(
            state_path=sp,
            iter_procs_fn=lambda: list(procs),
            apply_eco_fn=lambda pid: applied.append(pid) or pec.NORMAL_PRIORITY_CLASS,
            restore_eco_fn=lambda pid, prio: restored.append((pid, prio)) or True,
            get_proc_create_time_fn=lambda pid: ct_map.get(pid),
            self_pids={9999},
            on_log=logs.append,
        )

        r1 = ctrl.enter_eco_mode(exclude_names="custom_keep.exe")
        assert r1["active"] is True
        assert r1["total"] == 5
        assert applied == [1001, 1002, 1003, 1004, 1007]
        assert ctrl.is_active() is True
        assert ctrl.tracked_count() == 5
        assert pec.ProcessEcoStateStore.load(path=sp)["active"] is True
        assert any("TdxW.exe" in l and "EcoQoS" in l for l in logs)

        # 新启动一个进程，sweep 仅增量操作新 PID
        procs.append({"pid": 1006, "name": "Weixin.exe", "exe": r"D:\WX\Weixin.exe", "create_time": 200.0})
        ct_map[1006] = 200.0
        r2 = ctrl.sweep_new_processes(exclude_names="custom_keep.exe")
        assert r2["added"] == 1
        assert r2["total"] == 6
        assert applied == [1001, 1002, 1003, 1004, 1007, 1006]

        # 恢复全部并清空状态文件
        r3 = ctrl.restore_all(reason="wake")
        assert r3["restored"] == 6
        assert sorted(p for p, _ in restored) == [1001, 1002, 1003, 1004, 1006, 1007]
        assert all(prio == pec.NORMAL_PRIORITY_CLASS for _, prio in restored)
        assert ctrl.is_active() is False
        assert ctrl.tracked_count() == 0
        assert pec.ProcessEcoStateStore.load(path=sp)["tracked"] == []


def test_process_eco_skips_recycled_pid_on_restore():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "process_eco_state.json"
        restored = []
        ct_map = {3001: 1000.0, 3002: 1000.0}
        procs = [
            {"pid": 3001, "name": "TdxW.exe", "exe": r"D:\Tdx\TdxW.exe", "create_time": 1000.0},
            {"pid": 3002, "name": "hexin.exe", "exe": r"D:\THS\hexin.exe", "create_time": 1000.0},
        ]

        ctrl = pec.ProcessEcoController(
            state_path=sp,
            iter_procs_fn=lambda: list(procs),
            apply_eco_fn=lambda pid: 0x20,
            restore_eco_fn=lambda pid, prio: restored.append(pid) or True,
            get_proc_create_time_fn=lambda pid: ct_map.get(pid),
            self_pids=set(),
        )
        ctrl.enter_eco_mode()
        # 模拟 3002 退出后 PID 被新进程复用（create_time 偏移 > 2s）
        ct_map[3002] = 1050.0
        stats = ctrl.restore_all()
        assert stats["restored"] == 1
        assert stats["skipped_recycled"] == 1
        assert restored == [3001]


def test_process_eco_protects_shell_xaml_webview2_and_ime():
    """Shell / WinUI3 / WebView2 / 输入法绝不进入 EcoQoS，普通交易与浏览器应用仍正常节能。"""
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "process_eco_state.json"
        applied = []
        procs = [
            {"pid": 4001, "name": "msedgewebview2.exe", "exe": r"C:\Program Files (x86)\Microsoft\EdgeWebView\msedgewebview2.exe", "create_time": 10.0},
            {"pid": 4002, "name": "SGTool.exe", "exe": r"C:\Program Files (x86)\SogouInput\SGTool.exe", "create_time": 11.0},
            {"pid": 4003, "name": "SogouImeBroker.exe", "exe": r"C:\Program Files (x86)\SogouInput\SogouImeBroker.exe", "create_time": 12.0},
            {"pid": 4004, "name": "WindowsTerminal.exe", "exe": r"C:\Program Files\WindowsApps\WT\WindowsTerminal.exe", "create_time": 13.0},
            {"pid": 4005, "name": "RuntimeBroker.exe", "exe": r"C:\Other\RuntimeBroker.exe", "create_time": 14.0},
            {"pid": 4006, "name": "SystemSettings.exe", "exe": r"C:\Other\SystemSettings.exe", "create_time": 15.0},
            {"pid": 4007, "name": "ApplicationFrameHost.exe", "exe": r"C:\Other\ApplicationFrameHost.exe", "create_time": 16.0},
            {"pid": 4008, "name": "sihost.exe", "exe": r"C:\Other\sihost.exe", "create_time": 17.0},
            {"pid": 4009, "name": "ChsIME.exe", "exe": r"C:\Other\ChsIME.exe", "create_time": 18.0},
            {"pid": 4010, "name": "keymanager.exe", "exe": r"C:\Program Files (x86)\ATNSOFT\keymanager.exe", "create_time": 19.0},
            {"pid": 4011, "name": "CLaunch.exe", "exe": r"C:\JohnsonProgram\CLaunch\CLaunch.exe", "create_time": 20.0},
            # 仍应正常切入 EcoQoS 的进程
            {"pid": 4101, "name": "TdxW.exe", "exe": r"D:\Tdx\TdxW.exe", "create_time": 30.0},
            {"pid": 4102, "name": "hexin.exe", "exe": r"D:\THS\hexin.exe", "create_time": 31.0},
        ]
        ctrl = pec.ProcessEcoController(
            state_path=sp,
            iter_procs_fn=lambda: list(procs),
            apply_eco_fn=lambda pid: applied.append(pid) or pec.NORMAL_PRIORITY_CLASS,
            restore_eco_fn=lambda pid, prio: True,
            get_proc_create_time_fn=lambda pid: 30.0,
            self_pids=set(),
        )
        res = ctrl.enter_eco_mode()
        assert res["total"] == 2
        assert applied == [4101, 4102]


def test_process_eco_restore_retains_failed_entries_for_retry():
    """恢复失败的 PID 不得被静默清空，必须保留在内存与状态文件中待下次重试。"""
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "process_eco_state.json"
        allow_fail = {"flag": True}
        logs = []
        procs = [
            {"pid": 5001, "name": "TdxW.exe", "exe": r"D:\Tdx\TdxW.exe", "create_time": 100.0},
            {"pid": 5002, "name": "hexin.exe", "exe": r"D:\THS\hexin.exe", "create_time": 101.0},
        ]
        ct_map = {5001: 100.0, 5002: 101.0}

        def _restore(pid, prio):
            if pid == 5002 and allow_fail["flag"]:
                return False
            return True

        ctrl = pec.ProcessEcoController(
            state_path=sp,
            iter_procs_fn=lambda: list(procs),
            apply_eco_fn=lambda pid: pec.NORMAL_PRIORITY_CLASS,
            restore_eco_fn=_restore,
            get_proc_create_time_fn=lambda pid: ct_map.get(pid),
            self_pids=set(),
            on_log=logs.append,
        )
        ctrl.enter_eco_mode()
        s1 = ctrl.restore_all(reason="wake")
        assert s1["restored"] == 1
        assert s1["failed"] == 1
        assert ctrl.is_active() is False
        assert ctrl.tracked_count() == 1
        saved = pec.ProcessEcoStateStore.load(path=sp)
        assert [e["pid"] for e in saved["tracked"]] == [5002]
        assert any("失败保留待重试 1 个" in l for l in logs)

        allow_fail["flag"] = False
        s2 = ctrl.restore_all(reason="retry")
        assert s2["restored"] == 1
        assert s2["failed"] == 0
        assert ctrl.tracked_count() == 0
        assert pec.ProcessEcoStateStore.load(path=sp)["tracked"] == []

        # 持续失败达 3 次上限后自动放弃，杜绝轮询死循环刷日志
        allow_fail["flag"] = True
        ctrl.enter_eco_mode()
        r1 = ctrl.restore_all(reason="wake")
        r2 = ctrl.restore_all(reason="wake")
        r3 = ctrl.restore_all(reason="wake")
        assert r1["failed"] == 1 and r1["dropped"] == 0
        assert r2["failed"] == 1 and r2["dropped"] == 0
        assert r3["failed"] == 0 and r3["dropped"] == 1
        assert ctrl.tracked_count() == 0
        assert pec.ProcessEcoStateStore.load(path=sp)["tracked"] == []


def test_process_eco_crash_recovery_from_persisted_state():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "process_eco_state.json"
        pec.ProcessEcoStateStore.save(
            {
                "active": True,
                "tracked": [
                    {"pid": 4001, "create_time": 500.0, "name": "TdxW.exe", "orig_priority": 0x20},
                    {"pid": 4002, "create_time": 501.0, "name": "gone.exe", "orig_priority": 0x20},
                ],
            },
            path=sp,
        )
        restored = []
        ctrl = pec.ProcessEcoController(
            state_path=sp,
            restore_eco_fn=lambda pid, prio: restored.append((pid, prio)) or True,
            get_proc_create_time_fn=lambda pid: 500.5 if pid == 4001 else None,
            self_pids=set(),
        )
        cnt = ctrl.recover_stale_throttled()
        assert cnt == 1
        assert restored == [(4001, 0x20)]
        assert pec.ProcessEcoStateStore.load(path=sp)["active"] is False
        assert pec.ProcessEcoStateStore.load(path=sp)["tracked"] == []


def test_power_plan_worker_process_eco_auto_enter_and_restore():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "process_eco_state.json"
        events = []

        class _FakeDisplayEco:
            def is_in_switch_grace(self, _now=None):
                return False

            def is_auto_switched_to_internal(self):
                return False

            def can_auto_switch(self, _now=None):
                return False

        class _FakeProcEco:
            def __init__(self):
                self.active = False

            def is_active(self):
                return self.active

            def tracked_count(self):
                return 3 if self.active else 0

            def enter_eco_mode(self, exclude_names=None, use_builtin_excludes=True):
                self.active = True
                events.append(("enter", exclude_names))
                return {"active": True, "added": 3, "total": 3}

            def sweep_new_processes(self, exclude_names=None, use_builtin_excludes=True):
                events.append(("sweep", exclude_names))
                return {"active": True, "added": 0, "total": 3}

            def restore_all(self, reason="wake"):
                self.active = False
                events.append(("restore", reason))
                return {"restored": 3}

        idle = [120.0]
        active = ["normal-guid"]
        w = ppm.PowerPlanWorker(
            get_idle=lambda: idle[0],
            get_active=lambda: active[0],
            set_active=lambda g: active.__setitem__(0, g) or True,
            write_state=lambda **kw: True,
            display_eco=_FakeDisplayEco(),
            process_eco=_FakeProcEco(),
        )
        w.cfg = dict(
            ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
            enabled=True,
            normal_guid="normal-guid",
            low_guid="low-guid",
            idle_minutes=1,
            display_eco_enabled=False,
            process_eco_enabled=True,
            high_perf_start="08:00",
            high_perf_end="15:30",
            high_perf_days=[0, 1, 2, 3, 4],
            use_trade_calendar=False,
            schedules=None,
            restore_normal_on_exit=True,
        )

        # 时段外且停手 120s -> 进入低功耗 + 进程 EcoQoS
        assert w.tick(now=_dt(2026, 12, 29, 16, 0)) == "low"
        assert events[-1] == ("enter", "")

        # 动键鼠 -> 切回常规 + 自动还原进程性能
        idle[0] = 0.0
        assert w.tick(now=_dt(2026, 12, 29, 16, 1)) == "normal"
        assert events[-1] == ("restore", "wake")

        # 再次进低功耗后调用 stop() -> 退出必还原进程性能
        idle[0] = 120.0
        assert w.tick(now=_dt(2026, 12, 29, 16, 3)) == "low"
        w.stop()
        assert events[-1] == ("restore", "exit")


def test_detect_active_build_process_and_power_worker_guard():
    # 1. detect_active_build_process 精准识别编译器与 nuitka/PyInstaller，忽略 pytest 与普通 python
    assert pec.detect_active_build_process(lambda: [
        {"pid": 10, "name": "python.exe", "cmdline": ["python.exe", "-m", "pytest", "tests/"]},
        {"pid": 11, "name": "python.exe", "cmdline": ["python.exe", "app.py"]},
    ]) is None
    assert pec.detect_active_build_process(lambda: [
        {"pid": 12, "name": "clang-cl.exe"},
    ]) == "clang-cl.exe"
    assert pec.detect_active_build_process(lambda: [
        {"pid": 13, "name": "python.exe", "cmdline": ["python.exe", "-m", "nuitka", "run_ats.py"]},
    ]) == "nuitka(python.exe)"
    assert pec.detect_active_build_process(lambda: [
        {"pid": 14, "name": "python.exe", "cmdline": ["python.exe", "-m", "PyInstaller", "app.spec"]},
    ]) == "pyinstaller(python.exe)"
    assert pec.detect_active_build_process(lambda: [
        {"pid": 15, "name": "python.exe", "cmdline": ["python.exe", "scons.py", "-j16"]},
    ]) == "scons(python.exe)"
    assert pec.detect_active_build_process(lambda: [
        {"pid": 16, "name": "python.exe", "cmdline": ["python.exe", r"D:\build\run_ats.onefile-build\helper.py"]},
    ]) == "nuitka(python.exe)"
    assert pec.detect_active_build_process(lambda: [
        {"pid": 17, "name": "zstd.exe"},
    ]) == "zstd.exe"

    # 2. ProcessEcoController 不节流 clang-cl 与 nuitka 进程
    with tempfile.TemporaryDirectory() as td:
        applied = []
        procs = [
            {"pid": 101, "name": "clang-cl.exe", "exe": r"D:\llvm\clang-cl.exe", "create_time": 1.0},
            {"pid": 102, "name": "python.exe", "exe": r"D:\py\python.exe", "create_time": 2.0, "cmdline": ["python.exe", "-m", "nuitka", "run_ats.py"]},
            {"pid": 103, "name": "TdxW.exe", "exe": r"D:\Tdx\TdxW.exe", "create_time": 3.0},
        ]
        ctrl = pec.ProcessEcoController(
            state_path=Path(td) / "pe.json",
            iter_procs_fn=lambda: list(procs),
            apply_eco_fn=lambda pid: applied.append(pid) or 0x20,
            restore_eco_fn=lambda pid, prio: True,
            self_pids=set(),
        )
        ctrl.enter_eco_mode()
        assert applied == [103]

    # 3. PowerPlanWorker 在时段外停手期间遇到编译进程保持 normal，结束后立即切 low
    building = ["nuitka(python.exe)"]
    active = ["low-guid"]
    eco_events = []

    class _FakeDisplayEco:
        def is_in_switch_grace(self, _now=None): return False
        def is_auto_switched_to_internal(self): return False
        def can_auto_switch(self, _now=None): return False

    class _FakeProcEco:
        def __init__(self): self.active = False
        def is_active(self): return self.active
        def enter_eco_mode(self, exclude_names=None, use_builtin_excludes=True):
            self.active = True
            eco_events.append("enter")
        def sweep_new_processes(self, exclude_names=None, use_builtin_excludes=True):
            eco_events.append("sweep")
        def restore_all(self, reason="wake"):
            self.active = False
            eco_events.append("restore")

    w = ppm.PowerPlanWorker(
        get_idle=lambda: 300.0,
        get_active=lambda: active[0],
        set_active=lambda g: active.__setitem__(0, g) or True,
        write_state=lambda **kw: True,
        display_eco=_FakeDisplayEco(),
        process_eco=_FakeProcEco(),
        detect_build_proc=lambda: building[0],
    )
    w.cfg = dict(
        ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
        enabled=True,
        normal_guid="normal-guid",
        low_guid="low-guid",
        idle_minutes=1,
        display_eco_enabled=False,
        process_eco_enabled=True,
        high_perf_start="08:00",
        high_perf_end="15:30",
        high_perf_days=[0, 1, 2, 3, 4],
        use_trade_calendar=False,
        schedules=None,
    )
    from unittest import mock

    now = {"t": 100.0}
    with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
        assert w.tick(now=_dt(2026, 12, 29, 22, 0)) == "normal"
        assert active[0] == "normal-guid"
        assert eco_events == []

        # Nuitka 阶段间隙 30s 未扫到子进程：处于 60s 退出防抖冷却期，继续保持高性能不切蓝灯
        building[0] = None
        now["t"] = 130.0
        assert w.tick(now=_dt(2026, 12, 29, 22, 1)) is None
        assert active[0] == "normal-guid"
        assert eco_events == []
        assert "冷却" in w._last_rule_name

        # 冷却满 60s 后正式确认构建结束，恢复切回 low 并进 EcoQoS
        now["t"] = 165.0
        assert w.tick(now=_dt(2026, 12, 29, 22, 2)) == "low"
        assert active[0] == "low-guid"
        assert eco_events == ["enter"]


def test_suspend_controller_whitelist_hardblock_and_sync():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "suspend_state.json"
        suspended = []
        resumed = []
        procs = [
            {"pid": 100, "name": "TdxW.exe", "exe": r"D:\TDX\TdxW.exe", "create_time": 10.0},
            {"pid": 101, "name": "mainfree.exe", "exe": r"D:\DFCF\mainfree.exe", "create_time": 20.0},
            {"pid": 102, "name": "xiadan.exe", "exe": r"D:\THS\xiadan.exe", "create_time": 30.0},
            {"pid": 103, "name": "explorer.exe", "exe": r"C:\Windows\explorer.exe", "create_time": 40.0},
            {"pid": 104, "name": "instock_MonitorTK_Nuita.exe", "exe": r"D:\ATS\instock_MonitorTK_Nuita.exe", "create_time": 50.0},
            {"pid": 105, "name": "Weixin.exe", "exe": r"D:\Weixin\Weixin.exe", "create_time": 60.0},
            {"pid": 106, "name": "unlisted.exe", "exe": r"D:\Other\unlisted.exe", "create_time": 70.0},
        ]
        ct_map = {p["pid"]: p["create_time"] for p in procs}
        logs = []
        ctrl = pec.ProcessSuspendController(
            state_path=sp,
            iter_procs_fn=lambda: list(procs),
            suspend_fn=lambda pid: suspended.append(pid) or True,
            resume_fn=lambda pid: resumed.append(pid) or True,
            get_proc_create_time_fn=lambda pid: ct_map.get(pid),
            self_pids={9999},
            on_log=logs.append,
        )
        # 即便用户误把 xiadan / explorer / TK / Weixin 填入白名单也绝不挂起
        wl = "TdxW.exe, mainfree.exe, xiadan.exe, explorer.exe, instock_MonitorTK_Nuita.exe, Weixin.exe"
        res = ctrl.enter_suspend_mode(wl)
        assert res["total"] == 2
        assert suspended == [100, 101]
        assert ctrl.is_active() is True

        # 白名单移除 mainfree.exe，并新增启动 hexin.exe -> 立即恢复 101 并挂起 107
        procs.append({"pid": 107, "name": "hexin.exe", "exe": r"D:\THS\hexin.exe", "create_time": 80.0})
        ct_map[107] = 80.0
        sync = ctrl.sweep_and_sync("TdxW.exe, hexin.exe")
        assert sync["removed"] == 1
        assert sync["added"] == 1
        assert resumed == [101]
        assert suspended == [100, 101, 107]

        # PID 复用保护：100 create_time 变化跳过，107 正常恢复
        ct_map[100] = 9999.0
        fin = ctrl.resume_all(reason="wake")
        assert fin["resumed"] == 1
        assert fin["skipped_recycled"] == 1
        assert resumed == [101, 107]
        assert ctrl.is_active() is False


def test_suspend_controller_recover_stale_after_crash():
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "suspend_state.json"
        pec.ProcessSuspendStateStore.save(
            {
                "active": True,
                "tracked": [
                    {"pid": 200, "create_time": 55.0, "name": "TdxW.exe"},
                    {"pid": 201, "create_time": 66.0, "name": "gone.exe"},
                ],
            },
            path=sp,
        )
        resumed = []
        ctrl = pec.ProcessSuspendController(
            state_path=sp,
            resume_fn=lambda pid: resumed.append(pid) or True,
            get_proc_create_time_fn=lambda pid: 55.0 if pid == 200 else None,
        )
        assert ctrl.recover_stale_suspended() == 1
        assert resumed == [200]
        assert pec.ProcessSuspendStateStore.load(path=sp)["tracked"] == []


def test_power_plan_worker_suspend_delay_and_instant_resume():
    from unittest import mock

    now = {"t": 100.0}
    idle = {"v": 300.0}
    active = ["low-guid"]
    events = []

    class _FakeSuspend:
        def __init__(self): self.active = False
        def is_active(self): return self.active
        def tracked_count(self): return 2 if self.active else 0
        def enter_suspend_mode(self, wl):
            self.active = True
            events.append(("enter", wl))
        def sweep_and_sync(self, wl):
            events.append(("sweep", wl))
        def resume_all(self, reason="wake"):
            self.active = False
            events.append(("resume", reason))

    class _NoopEco:
        def is_in_switch_grace(self, _m=None): return False
        def is_in_remote_session(self): return False
        def is_local_active_session(self): return True
        def is_auto_switched_to_internal(self): return False
        def can_auto_switch(self, _m=None): return False

    w = ppm.PowerPlanWorker(
        get_idle=lambda: idle["v"],
        get_active=lambda: active[0],
        set_active=lambda g: active.__setitem__(0, g) or True,
        write_state=lambda **kw: True,
        display_eco=_NoopEco(),
        process_suspend=_FakeSuspend(),
    )
    w.cfg = dict(
        ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
        enabled=True,
        normal_guid="normal-guid",
        low_guid="low-guid",
        idle_minutes=1,
        display_eco_enabled=False,
        process_suspend_enabled=True,
        process_suspend_names="mainfree.exe, TdxW.exe",
        process_suspend_delay_sec=60,
        high_perf_start="08:00",
        high_perf_end="15:30",
        high_perf_days=[0, 1, 2, 3, 4],
        use_trade_calendar=False,
        schedules=None,
    )
    night = _dt(2026, 12, 30, 22, 0)
    with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
        w.tick(night)
        assert events == []  # 刚进低功耗，未满 60s 不挂起
        now["t"] = 130.0
        w.tick(night)
        assert events == []
        now["t"] = 165.0
        w.tick(night)
        assert events == [("enter", "mainfree.exe, TdxW.exe")]
        # 唤醒立即恢复
        idle["v"] = 0.0
        now["t"] = 180.0
        w.tick(night)
        assert events == [("enter", "mainfree.exe, TdxW.exe"), ("resume", "wake")]


def test_sample_running_processes_for_suspend_aggregation_and_protection():
    snaps = [
        [
            {"pid": 10, "create_time": 1.0, "name": "TdxW.exe", "exe": r"D:\TDX\TdxW.exe", "cpu_total_s": 10.0, "rss_mb": 300.0},
            {"pid": 11, "create_time": 1.0, "name": "chrome.exe", "exe": r"C:\Program Files\Chrome\chrome.exe", "cpu_total_s": 5.0, "rss_mb": 200.0},
            {"pid": 12, "create_time": 1.0, "name": "chrome.exe", "exe": r"C:\Program Files\Chrome\chrome.exe", "cpu_total_s": 8.0, "rss_mb": 400.0},
            {"pid": 13, "create_time": 1.0, "name": "xiadan.exe", "exe": r"D:\THS\xiadan.exe", "cpu_total_s": 2.0, "rss_mb": 150.0},
            {"pid": 14, "create_time": 1.0, "name": "explorer.exe", "exe": r"C:\Windows\explorer.exe", "cpu_total_s": 1.0, "rss_mb": 120.0},
            {"pid": 15, "create_time": 1.0, "name": "syshelper.exe", "exe": r"C:\Windows\System32\syshelper.exe", "cpu_total_s": 0.5, "rss_mb": 30.0},
        ],
        [
            {"pid": 10, "create_time": 1.0, "name": "TdxW.exe", "exe": r"D:\TDX\TdxW.exe", "cpu_total_s": 10.08, "rss_mb": 320.0},
            {"pid": 11, "create_time": 1.0, "name": "chrome.exe", "exe": r"C:\Program Files\Chrome\chrome.exe", "cpu_total_s": 5.10, "rss_mb": 220.0},
            {"pid": 12, "create_time": 1.0, "name": "chrome.exe", "exe": r"C:\Program Files\Chrome\chrome.exe", "cpu_total_s": 8.14, "rss_mb": 430.0},
            {"pid": 13, "create_time": 1.0, "name": "xiadan.exe", "exe": r"D:\THS\xiadan.exe", "cpu_total_s": 2.05, "rss_mb": 155.0},
            {"pid": 14, "create_time": 1.0, "name": "explorer.exe", "exe": r"C:\Windows\explorer.exe", "cpu_total_s": 1.01, "rss_mb": 125.0},
            {"pid": 15, "create_time": 1.0, "name": "syshelper.exe", "exe": r"C:\Windows\System32\syshelper.exe", "cpu_total_s": 0.51, "rss_mb": 31.0},
        ],
    ]
    ts = iter([100.0, 101.0])
    idx = {"i": 0}

    def _collect():
        data = snaps[idx["i"]]
        idx["i"] += 1
        return data

    rows = pec.sample_running_processes_for_suspend(
        sample_sec=1.0,
        whitelist_names="TdxW.exe, mainfree.exe",
        collect_fn=_collect,
        sleep_fn=lambda _s: None,
        clock_fn=lambda: next(ts),
        self_pids={9999},
    )
    by_name = {r["name_lower"]: r for r in rows}

    # 非保护运行中进程按 CPU 降序排在最前
    assert [r["name_lower"] for r in rows[:2]] == ["chrome.exe", "tdxw.exe"]
    assert by_name["chrome.exe"]["cpu_pct"] == 24.0
    assert by_name["chrome.exe"]["rss_mb"] == 650.0
    assert by_name["chrome.exe"]["pid_count"] == 2
    assert by_name["chrome.exe"]["protected"] is False
    assert by_name["tdxw.exe"]["cpu_pct"] == 8.0
    assert by_name["tdxw.exe"]["whitelisted"] is True
    assert by_name["tdxw.exe"]["is_default"] is True

    # 白名单中未运行进程保留并标记 running=False
    assert by_name["mainfree.exe"]["running"] is False
    assert by_name["mainfree.exe"]["whitelisted"] is True

    # 受保护进程严格标记 protected=True
    assert by_name["xiadan.exe"]["protected"] is True
    assert by_name["explorer.exe"]["protected"] is True
    assert by_name["syshelper.exe"]["protected"] is True


def test_power_plan_dialog_scroll_area_and_suspend_whitelist_dialog(monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QScrollArea

    app = QApplication.instance() or QApplication([])
    assert app is not None

    with tempfile.TemporaryDirectory() as td:
        dpath = Path(td)
        monkeypatch.setattr(ppm.PowerPlanStore, "data_dir", classmethod(lambda cls: dpath))
        monkeypatch.setattr(
            ppm, "list_plans",
            lambda: [{"guid": "g-norm", "name": "平衡", "active": True}, {"guid": "g-low", "name": "管理器-低功耗闲置", "active": False}],
        )
        monkeypatch.setattr(ppm, "list_backups", lambda: [])
        monkeypatch.setattr(ppm, "get_active_scheme_guid", lambda: "g-norm")
        monkeypatch.setattr(ppm, "get_conservation_mode", lambda: {"supported": False, "enabled": False, "reason": "test"})

        # 1. SuspendWhitelistDialog: 保护拦截、搜索、勾选与结果导出
        dlg = ppm.SuspendWhitelistDialog(
            current_names="TdxW.exe, xiadan.exe, mainfree.exe",
            auto_scan=False,
        )
        # 初始化时自动剔除受保护进程 xiadan.exe
        assert "xiadan.exe" not in dlg.selected_names_text().lower()
        dlg.set_rows([
            {
                "name": "chrome.exe", "name_lower": "chrome.exe", "cpu_pct": 18.5, "rss_mb": 640.0,
                "pid_count": 5, "running": True, "whitelisted": False, "is_default": False,
                "protected": False, "protect_reason": "", "exe": r"C:\Chrome\chrome.exe",
            },
            {
                "name": "TdxW.exe", "name_lower": "tdxw.exe", "cpu_pct": 7.2, "rss_mb": 310.0,
                "pid_count": 1, "running": True, "whitelisted": True, "is_default": True,
                "protected": False, "protect_reason": "", "exe": r"D:\TDX\TdxW.exe",
            },
            {
                "name": "xiadan.exe", "name_lower": "xiadan.exe", "cpu_pct": 1.0, "rss_mb": 120.0,
                "pid_count": 1, "running": True, "whitelisted": False, "is_default": False,
                "protected": True, "protect_reason": "交易/量化/工具核心保护", "exe": r"D:\THS\xiadan.exe",
            },
        ])
        # 默认隐藏受保护进程，仅显示 chrome / TdxW / mainfree(未运行)
        shown_names = [dlg.tbl_procs.item(r, 1).text() for r in range(dlg.tbl_procs.rowCount())]
        assert "chrome.exe" in shown_names
        assert "TdxW.exe" in shown_names
        assert "xiadan.exe" not in shown_names

        # 搜索 xiadan 自动显现且复选框禁用
        dlg.edt_search.setText("xiadan")
        assert dlg.tbl_procs.rowCount() == 1
        assert dlg.tbl_procs.item(0, 1).text() == "xiadan.exe"
        assert not (dlg.tbl_procs.item(0, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable)

        # 清空搜索并勾选 chrome.exe（第 0 行）
        dlg.edt_search.setText("")
        dlg.tbl_procs.item(0, 0).setCheckState(Qt.CheckState.Checked)
        selected = dlg.selected_names_text().lower()
        assert "chrome.exe" in selected
        assert "tdxw.exe" in selected
        assert "mainfree.exe" in selected
        dlg.close()

        # 2. PowerPlanDialog: 双 Tab 均包裹 QScrollArea，矮窗口缩放不挤压且含选择器按钮
        ppd = ppm.PowerPlanDialog(worker=None)
        assert isinstance(ppd.scroll_main, QScrollArea)
        assert isinstance(ppd.scroll_maint, QScrollArea)
        assert ppd.scroll_main.widgetResizable() is True
        assert ppd.scroll_maint.widgetResizable() is True
        assert ppd.btn_pick_suspend_procs is not None
        assert ppd.minimumHeight() <= 460
        ppd.resize(760, 440)
        ppd.show()
        app.processEvents()
        assert ppd.tbl_schedules.height() >= 120
        assert ppd.tbl_schedules_handle is not None
        assert ppd.tbl_schedules_handle.cursor().shape() == Qt.CursorShape.SizeVerCursor

        # 手动调整策略表高度并持久化，重开弹窗自动恢复
        ppd._apply_schedule_table_height(210, persist=True)
        assert ppd.tbl_schedules.height() == 210
        ppd.close()

        ppd2 = ppm.PowerPlanDialog(worker=None)
        assert ppd2.tbl_schedules.height() == 210
        # 边界钳制 [80, 560]
        ppd2._apply_schedule_table_height(10, persist=False)
        assert ppd2.tbl_schedules.height() == 80
        ppd2._apply_schedule_table_height(999, persist=False)
        assert ppd2.tbl_schedules.height() == 560
        # 双击自动贴合当前行数并持久化
        ppd2._autofit_schedule_table_height()
        assert 80 <= ppd2.tbl_schedules.height() <= 320
        ppd2.close()


def test_dwm_auto_restart_pseudo_input_grace_prevents_false_wake():
    from unittest import mock

    now = {"t": 100.0}
    idle = {"v": 700.0}
    active = ["low-guid"]
    restarts = []

    class _NoopEco:
        def is_in_switch_grace(self, _m=None): return False
        def is_in_remote_session(self): return False
        def is_local_active_session(self): return True
        def is_auto_switched_to_internal(self): return True
        def can_auto_switch(self, _m=None): return False

    w = ppm.PowerPlanWorker(
        get_idle=lambda: idle["v"],
        get_active=lambda: active[0],
        set_active=lambda g: active.__setitem__(0, g) or True,
        write_state=lambda **kw: True,
        display_eco=_NoopEco(),
        detect_build_proc=lambda: None,
        interrupt_reader=lambda: 9000.0,
        proc_cpu_sampler=lambda: (88.0, [("dwm.exe", 6380, 77.7, 120.0)]),
        dwm_restart_fn=lambda: restarts.append(now["t"]) or (True, "ok"),
        dwm_task_available_fn=lambda: True,
    )
    w.cfg = dict(
        ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
        enabled=True,
        normal_guid="normal-guid",
        low_guid="low-guid",
        idle_minutes=1,
        display_eco_enabled=False,
        process_eco_enabled=False,
        interrupt_alert_enabled=True,
        interrupt_alert_threshold=5000,
        cpu_alert_pct=80.0,
        interrupt_alert_consecutive=3,
        dwm_auto_restart_enabled=True,
        dwm_auto_restart_cpu_pct=20.0,
        dwm_auto_restart_verify_delay_sec=45.0,
        high_perf_start="08:00",
        high_perf_end="15:30",
        high_perf_days=[0, 1, 2, 3, 4],
        use_trade_calendar=False,
        schedules=None,
    )
    night = _dt(2026, 12, 30, 18, 25)
    with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
        w.tick(night)
        for t in (161.0, 222.0, 283.0):
            now["t"] = t
            w.tick(night)
        assert restarts == [283.0]
        assert w._anomaly_state == "verifying_dwm"

        # 1) 重启 dwm.exe 后 +16s OS idle 被重置为 0 -> 前 20s 保护吸收，绝不切回 normal
        idle["v"] = 0.0
        now["t"] = 299.0
        assert w.tick(night) is None
        assert active[0] == "low-guid"

        # 2) +25s ~ +62s OS idle 仅单调爬升 (4s -> 41s < idle_minutes=1min=60s) -> 仍为无人操作，绝不擦边弹回双屏!
        idle["v"] = 4.0
        now["t"] = 308.0
        assert w.tick(night) is None
        assert active[0] == "low-guid"
        idle["v"] = 41.0
        now["t"] = 345.0
        assert w.tick(night) is None
        assert active[0] == "low-guid"

        # 3) 此时用户真正动了键鼠（OS idle 从 41s 回落到 0.5s）-> 立刻解除锁定并在 1s 内唤醒!
        idle["v"] = 0.5
        now["t"] = 346.0
        assert w.tick(night) == "normal"
        assert active[0] == "normal-guid"
