# -*- coding: utf-8 -*-
import base64
import datetime
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webTools.window_manager import legion_thermal_controller as ltc
from webTools.window_manager import power_plan_manager as ppm


def _dt(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi)


class TestLegionCommandBuilders(unittest.TestCase):
    def test_script_encode_and_headless_command(self):
        script = ltc.build_set_mode_ps_script(ltc.LEGION_MODE_QUIET)
        self.assertIn("LENOVO_GAMEZONE_DATA", script)
        self.assertIn("SetSmartFanMode", script)
        self.assertIn("[uint32]1", script)

        b64 = ltc.encode_ps_command(script)
        decoded = base64.b64decode(b64).decode("utf-16le")
        self.assertEqual(decoded, script)

        cmd = ltc.build_headless_task_command(ltc.LEGION_MODE_BALANCED)
        self.assertTrue(cmd.startswith("conhost.exe --headless powershell.exe "))
        self.assertIn("-EncodedCommand ", cmd)
        # 确保 /TR 内不含引号，避免 schtasks 参数转义风险
        self.assertNotIn('"', cmd)

    def test_invalid_mode_raises(self):
        with self.assertRaises(ValueError):
            ltc.build_set_mode_ps_script(99)


class TestLegionDetectionAndTasks(unittest.TestCase):
    def test_is_supported_variants(self):
        self.assertTrue(ltc.is_legion_smart_fan_supported(runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"True\r\n")))
        self.assertFalse(ltc.is_legion_smart_fan_supported(runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"False\r\n")))
        self.assertFalse(ltc.is_legion_smart_fan_supported(runner=lambda *a, **k: SimpleNamespace(returncode=1, stdout=b"")))

        def boom(*a, **k):
            raise RuntimeError("boom")
        self.assertFalse(ltc.is_legion_smart_fan_supported(runner=boom))

    def test_register_tasks_single_uac_and_cancel(self):
        calls = []

        def fake_elevate(exe, params):
            calls.append((exe, params))
            return 42

        ok, msg = ltc.register_legion_mode_tasks(elevate_fn=fake_elevate)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        exe, params = calls[0]
        self.assertEqual(exe, "powershell.exe")
        self.assertIn("-EncodedCommand ", params)
        b64 = params.split("-EncodedCommand ", 1)[1].strip()
        decoded = base64.b64decode(b64).decode("utf-16le")
        self.assertIn("Register-ScheduledTask", decoded)
        self.assertIn(ltc.LEGION_TASK_QUIET, decoded)
        self.assertIn(ltc.LEGION_TASK_BALANCED, decoded)
        self.assertIn("conhost.exe", decoded)
        self.assertIn("--headless powershell.exe", decoded)
        self.assertIn("-RunLevel Highest", decoded)
        self.assertIn("-AllowStartIfOnBatteries", decoded)
        self.assertIn("UAC", msg)

        ok2, msg2 = ltc.register_legion_mode_tasks(elevate_fn=lambda e, p: 5)
        self.assertFalse(ok2)
        self.assertIn("5", msg2)

    def test_apply_mode_admin_and_non_admin(self):
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        ok_a, _ = ltc.apply_legion_thermal_mode(1, is_admin_fn=lambda: True, runner=fake_run)
        self.assertTrue(ok_a)
        self.assertEqual(seen[-1][0], "powershell.exe")
        self.assertIn("-EncodedCommand", seen[-1])

        ok_n, _ = ltc.apply_legion_thermal_mode(2, is_admin_fn=lambda: False, runner=fake_run)
        self.assertTrue(ok_n)
        self.assertEqual(seen[-1], ["schtasks.exe", "/Run", "/TN", ltc.LEGION_TASK_BALANCED])

        ok_bad, _ = ltc.apply_legion_thermal_mode(9, is_admin_fn=lambda: True, runner=fake_run)
        self.assertFalse(ok_bad)


class TestLegionControllerAndWorker(unittest.TestCase):
    def test_controller_dedup_unregistered_cooldown_and_failure(self):
        now = {"t": 100.0}
        applied = []
        logs = []
        reg = {"ok": False}
        ret = {"ok": True}

        def fake_apply(mode):
            applied.append(mode)
            return (ret["ok"], "ok" if ret["ok"] else "fail")

        ctrl = ltc.LegionThermalController(
            is_supported_fn=lambda: True,
            is_registered_fn=lambda: reg["ok"],
            is_admin_fn=lambda: False,
            apply_mode_fn=fake_apply,
            on_log=logs.append,
            monotonic_fn=lambda: now["t"],
            async_exec=False,
        )

        # 未注册仅提示一次，不执行切换
        self.assertFalse(ctrl.request_mode(1, reason="低功耗"))
        self.assertFalse(ctrl.request_mode(1, reason="低功耗"))
        self.assertEqual(applied, [])
        self.assertEqual(len(logs), 1)

        # 失败不污染 last_mode
        reg["ok"] = True
        ret["ok"] = False
        self.assertFalse(ctrl.request_mode(1, reason="低功耗"))
        self.assertIsNone(ctrl.last_mode)

        # 成功后记录 last_mode 并去重
        ret["ok"] = True
        self.assertTrue(ctrl.request_mode(1, reason="低功耗"))
        self.assertEqual(ctrl.last_mode, 1)
        self.assertFalse(ctrl.request_mode(1, reason="低功耗"))

        # 冷却期内拒绝频繁切换
        now["t"] = 101.0
        self.assertFalse(ctrl.request_mode(2, reason="唤醒"))
        now["t"] = 105.0
        self.assertTrue(ctrl.request_mode(2, reason="唤醒"))
        self.assertEqual(ctrl.last_mode, 2)

    def test_power_plan_worker_integration_and_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cfg.json"
            base = dict(ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG)
            self.assertFalse(base["legion_fnq_enabled"])
            ppm.PowerPlanStore.save(dict(base, legion_fnq_enabled=True), p, "PC-LEGION")
            self.assertTrue(ppm.PowerPlanStore.load(p, "PC-LEGION")["legion_fnq_enabled"])

        modes = []
        fake_ctrl = SimpleNamespace(
            last_mode=None,
            request_mode=lambda m, reason="", force=False, sync=False: (
                modes.append((m, reason, force, sync))
                or setattr(fake_ctrl, "last_mode", m)
                or True
            ),
        )
        state = {"active": "n"}
        build = {"proc": None}
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: state["active"],
            set_active=lambda g: state.__setitem__("active", g) or True,
            detect_build_proc=lambda: build["proc"],
            legion_thermal=fake_ctrl,
        )
        w.cfg = dict(
            ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            legion_fnq_enabled=True,
            restore_normal_on_exit=True,
        )
        night = _dt(2026, 12, 11, 20, 0)

        # 低功耗 -> 安静(1)
        w.tick(night)
        self.assertEqual(modes[-1][0], 1)

        # 编译守卫 -> 均衡(2)
        build["proc"] = "pyinstaller.exe"
        w.tick(night)
        self.assertEqual(modes[-1][0], 2)

        # 结束编译回低功耗 -> 安静(1)（需满 60s 编译守卫冷却期）
        build["proc"] = None
        w._build_guard_cooldown_sec = 0.0
        w.tick(night)
        self.assertEqual(modes[-1][0], 1)

        # 退出管理器时处于安静(1) -> 同步强制恢复均衡(2)
        w.stop()
        self.assertEqual(modes[-1][0], 2)
        self.assertTrue(modes[-1][2])
        self.assertTrue(modes[-1][3])


if __name__ == "__main__":
    unittest.main()
