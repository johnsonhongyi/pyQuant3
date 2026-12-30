# -*- coding: utf-8 -*-
import tempfile
from pathlib import Path

from webTools.window_manager import antigravity_autostart as aga


def test_find_antigravity_exe_adaptive_priority():
    existing = {
        r"C:\Custom\Antigravity.exe",
        r"C:\Running\Antigravity.exe",
    }
    assert aga.find_antigravity_exe(
        custom_path=r"C:\Custom\Antigravity.exe",
        exists_fn=lambda p: p in existing,
        running_exe_fn=lambda: r"C:\Running\Antigravity.exe",
        which_fn=lambda _n: None,
    ) == r"C:\Custom\Antigravity.exe"

    assert aga.find_antigravity_exe(
        custom_path=r"C:\Missing\Antigravity.exe",
        exists_fn=lambda p: p in existing,
        running_exe_fn=lambda: r"C:\Running\Antigravity.exe",
        which_fn=lambda _n: None,
    ) == r"C:\Running\Antigravity.exe"

    assert aga.find_antigravity_exe(
        custom_path="",
        exists_fn=lambda _p: False,
        running_exe_fn=lambda: "",
        which_fn=lambda _n: None,
    ) == ""


def test_autostart_store_persistence():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ag_auto.json"
        cfg = aga.AntigravityAutoStartStore.load(path=p, host="HOST-A")
        assert cfg["enabled"] is False
        assert cfg["hide_to_tray"] is True

        cfg["enabled"] = True
        cfg["hide_to_tray"] = False
        cfg["startup_delay_sec"] = 12
        assert aga.AntigravityAutoStartStore.save(cfg, path=p, host="HOST-A") is True

        loaded_a = aga.AntigravityAutoStartStore.load(path=p, host="HOST-A")
        assert loaded_a["enabled"] is True
        assert loaded_a["hide_to_tray"] is False
        assert loaded_a["startup_delay_sec"] == 12

        # 不同主机名互不污染
        loaded_b = aga.AntigravityAutoStartStore.load(path=p, host="HOST-B")
        assert loaded_b["enabled"] is False


def test_controller_launch_hide_and_restore_lifecycle():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ag_auto.json"
        running = {"pids": set()}
        launched = []
        win_ops = []
        poll_cnt = {"n": 0}
        logs = []

        def _enum(_pids, include_hidden):
            poll_cnt["n"] += 1
            if not running["pids"]:
                return []
            if poll_cnt["n"] < 2:
                return []
            return [12345] if include_hidden or True else []

        ctrl = aga.AntigravityAutoStartController(
            config_path=p,
            find_exe_fn=lambda _c: r"C:\Apps\Antigravity.exe",
            running_pids_fn=lambda: set(running["pids"]),
            enum_windows_fn=_enum,
            show_window_fn=lambda hw, cmd: win_ops.append((hw, cmd)) or True,
            launch_fn=lambda exe: (launched.append(exe), running["pids"].add(555)) and True,
            sleep_fn=lambda _s: None,
            on_log=logs.append,
        )
        ctrl.set_enabled(True)
        ok, _msg = ctrl.ensure_started_and_hidden(wait_timeout_sec=5.0, poll_interval_sec=0.5)
        assert ok is True
        assert launched == [r"C:\Apps\Antigravity.exe"]
        assert win_ops == [(12345, aga.SW_HIDE)]
        assert ctrl.has_hidden_windows() is True

        # 恢复显示窗口
        assert ctrl.show_windows() == 1
        assert win_ops[-1] == (12345, aga.SW_RESTORE)
        assert ctrl.has_hidden_windows() is False


def test_controller_skips_gracefully_when_exe_missing():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ag_auto.json"
        logs = []
        ctrl = aga.AntigravityAutoStartController(
            config_path=p,
            find_exe_fn=lambda _c: "",
            running_pids_fn=lambda: set(),
            on_log=logs.append,
        )
        ok, msg = ctrl.ensure_started_and_hidden()
        assert ok is False
        assert "未在本机自动检测到" in msg


def test_defer_until_low_power_schedule_and_persistence():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ag_auto.json"
        launched = []
        sleeps = []
        ctrl = aga.AntigravityAutoStartController(
            config_path=p,
            find_exe_fn=lambda _c: r"C:\Apps\Antigravity.exe",
            running_pids_fn=lambda: set(),
            enum_windows_fn=lambda _pids, _inc: [999],
            show_window_fn=lambda _hw, _cmd: True,
            launch_fn=lambda exe: launched.append(exe) or True,
            sleep_fn=lambda s: sleeps.append(s),
        )
        # 默认开启低功耗模式延迟启动且延迟为 5s
        cfg = ctrl.load_config()
        assert cfg["defer_until_low_power"] is True
        assert cfg["startup_delay_sec"] == 5

        ctrl.set_enabled(True)
        # 1. 非性能时段 + 开启低功耗延迟 -> 先挂起等待，不启动
        res = ctrl.schedule_on_manager_boot(is_perf_schedule=False, async_run=False)
        assert res == "waiting_low_power"
        assert ctrl.is_waiting_for_low_power() is True
        assert launched == []

        # 低功耗+独显释放逻辑完成回调 -> 立即拉起（仅触发一次）
        assert ctrl.notify_low_power_ready(async_run=False) is True
        assert ctrl.is_waiting_for_low_power() is False
        assert launched == [r"C:\Apps\Antigravity.exe"]
        assert ctrl.notify_low_power_ready(async_run=False) is False

    # 2. 性能时段 -> 延迟 5s 启动
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ag_auto2.json"
        launched, sleeps = [], []
        ctrl = aga.AntigravityAutoStartController(
            config_path=p,
            find_exe_fn=lambda _c: r"C:\Apps\Antigravity.exe",
            running_pids_fn=lambda: set(),
            enum_windows_fn=lambda _pids, _inc: [999],
            show_window_fn=lambda _hw, _cmd: True,
            launch_fn=lambda exe: launched.append(exe) or True,
            sleep_fn=lambda s: sleeps.append(s),
        )
        ctrl.set_enabled(True)
        res = ctrl.schedule_on_manager_boot(is_perf_schedule=True, async_run=False)
        assert res == "scheduled_5s"
        assert sleeps and sleeps[0] == 5
        assert launched == [r"C:\Apps\Antigravity.exe"]

    # 3. 关闭低功耗延迟 -> 非性能时段也按 5s 启动
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ag_auto3.json"
        launched, sleeps = [], []
        ctrl = aga.AntigravityAutoStartController(
            config_path=p,
            find_exe_fn=lambda _c: r"C:\Apps\Antigravity.exe",
            running_pids_fn=lambda: set(),
            enum_windows_fn=lambda _pids, _inc: [999],
            show_window_fn=lambda _hw, _cmd: True,
            launch_fn=lambda exe: launched.append(exe) or True,
            sleep_fn=lambda s: sleeps.append(s),
        )
        ctrl.set_enabled(True)
        ctrl.set_defer_until_low_power(False)
        assert ctrl.load_config()["defer_until_low_power"] is False
        res = ctrl.schedule_on_manager_boot(is_perf_schedule=False, async_run=False)
        assert res == "scheduled_5s"
        assert sleeps and sleeps[0] == 5
        assert launched == [r"C:\Apps\Antigravity.exe"]
