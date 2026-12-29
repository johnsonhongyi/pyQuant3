# -*- coding: utf-8 -*-
import datetime
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webTools.window_manager import power_plan_manager as ppm


def dt(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi)


# 2026-12-11 是周五，2026-12-12 是周六
CFG = dict(ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG)


class TestSchedule(unittest.TestCase):
    def test_window(self):
        self.assertTrue(ppm.in_high_perf_window(dt(2026, 12, 11, 10, 0), CFG))
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 11, 15, 30), CFG))
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 11, 8, 59), CFG))
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 12, 10, 0), CFG))  # 周六

    def test_cross_midnight(self):
        c = dict(CFG, high_perf_start="22:00", high_perf_end="02:00", high_perf_days=[0, 1, 2, 3, 4, 5, 6])
        self.assertTrue(ppm.in_high_perf_window(dt(2026, 12, 11, 23, 0), c))
        self.assertTrue(ppm.in_high_perf_window(dt(2026, 12, 11, 1, 0), c))
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 11, 12, 0), c))

    def test_decide(self):
        night = dt(2026, 12, 11, 20, 0)
        self.assertEqual(ppm.decide_target(night, CFG, 700), "low")
        self.assertEqual(ppm.decide_target(night, CFG, 5), "normal")      # 有输入立即回常规
        self.assertEqual(ppm.decide_target(dt(2026, 12, 11, 10, 0), CFG, 9999), "normal")
        self.assertEqual(ppm.decide_target(night, dict(CFG, idle_minutes=0), 0), "normal")
        self.assertEqual(ppm.decide_target(night, dict(CFG, idle_minutes=0), 20), "low")


class TestWorker(unittest.TestCase):
    def make(self, active, idle, **over):
        state = {"active": active}
        w = ppm.PowerPlanWorker(None, get_idle=lambda: idle,
                                get_active=lambda: state["active"],
                                set_active=lambda g: state.__setitem__("active", g) or True)
        w.cfg = dict(CFG, enabled=True, normal_guid="n", low_guid="l", **over)
        return w, state

    def test_switch_low_and_back(self):
        w, st = self.make("n", 700)
        self.assertEqual(w.tick(dt(2026, 12, 11, 20, 0)), "low")
        self.assertEqual(st["active"], "l")
        w._get_idle = lambda: 1
        self.assertEqual(w.tick(dt(2026, 12, 11, 20, 0)), "normal")
        self.assertEqual(st["active"], "n")

    def test_manual_plan_untouched(self):
        w, st = self.make("other", 700, ignore_external_plan_switch=False)
        self.assertIsNone(w.tick(dt(2026, 12, 11, 20, 0)))
        self.assertEqual(st["active"], "other")

    def test_ignore_external_plan_switch_default_and_persistence(self):
        self.assertTrue(ppm.PowerPlanStore.DEFAULT_MACHINE_CONFIG["ignore_external_plan_switch"])
        w, st = self.make("other", 700)
        # 默认开启：外部方案（如 ProcessLasso/Fn+Q 切换）在低功耗时段应被自动拉回低功耗计划
        self.assertEqual(w.tick(dt(2026, 12, 11, 20, 0)), "low")
        self.assertEqual(st["active"], "l")
        # 外部再次切换后，高性能时段应被自动拉回常规计划
        st["active"] = "beast_mode"
        self.assertEqual(w.tick(dt(2026, 12, 11, 10, 0)), "normal")
        self.assertEqual(st["active"], "n")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            ppm.PowerPlanStore.save(dict(CFG, ignore_external_plan_switch=False), p, "PC-X")
            self.assertFalse(ppm.PowerPlanStore.load(p, "PC-X")["ignore_external_plan_switch"])
            ppm.PowerPlanStore.save(dict(CFG, ignore_external_plan_switch=True), p, "PC-X")
            self.assertTrue(ppm.PowerPlanStore.load(p, "PC-X")["ignore_external_plan_switch"])
            # 历史配置缺该字段时应默认 True
            p.write_text(json.dumps({"machines": {"PC-OLD": {"enabled": True}}}), encoding="utf-8")
            self.assertTrue(ppm.PowerPlanStore.load(p, "PC-OLD")["ignore_external_plan_switch"])

    def test_inspect_dgpu_usage_parser(self):
        summary = b"NVIDIA GeForce RTX 4060 Laptop GPU, P8, 5.91 W, 1334 MiB, Enabled\n"
        full = (
            b"| Processes:                                                                              |\n"
            b"|    0   N/A  N/A           10704    C+G   C:\\Windows\\explorer.exe               N/A      |\n"
            b"|    0   N/A  N/A           48764      G   ...les\\Tencent\\Weixin\\Weixin.exe      N/A      |\n"
            b"|    0   N/A  N/A           55112      C   C:\\Tools\\compute_worker.exe           N/A      |\n"
            b"+-----------------------------------------------------------------------------------------+\n"
        )
        class _FakeProc:
            def __init__(self, rc, out):
                self.returncode = rc
                self.stdout = out
        calls = []
        def fake_run(cmd, **kw):
            calls.append(cmd)
            if "--query-gpu=" in " ".join(cmd):
                return _FakeProc(0, summary)
            return _FakeProc(0, full)
        res = ppm.inspect_dgpu_usage(runner=fake_run)
        self.assertTrue(res["available"])
        self.assertIn("P8", res["gpu_summary"])
        self.assertIn("5.91 W", res["gpu_summary"])
        self.assertEqual(
            res["processes"],
            ["explorer.exe(10704)", "Weixin.exe(48764)", "compute_worker.exe(55112)"],
        )
        self.assertIn("D3Cold", res["advice"])

    def test_runtime_state_heartbeat_refreshes_after_240s_and_on_switch(self):
        from unittest import mock

        writes = []
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: "l",
            set_active=lambda g: True,
            write_state=lambda **kw: writes.append(kw) or True,
        )
        now = {"t": 1000.0}
        with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
            w._emit_runtime_state("low", "l", "steady", "午休节能")
            self.assertEqual(len(writes), 1)
            # <240s 同 sig 去重不落盘
            now["t"] = 1100.0
            w._emit_runtime_state("low", "l", "steady", "午休节能")
            self.assertEqual(len(writes), 1)
            # >=240s 自动续签落盘，避免跨过 power_mode_bridge 600s 过期阈值
            now["t"] = 1245.0
            w._emit_runtime_state("low", "l", "steady", "午休节能")
            self.assertEqual(len(writes), 2)
            # switch 事件即使 sig 相同也立即刷新时间戳
            now["t"] = 1250.0
            w._emit_runtime_state("low", "l", "switch", "午休节能")
            self.assertEqual(len(writes), 3)

    def test_disabled(self):
        w, st = self.make("n", 700)
        w.cfg["enabled"] = False
        self.assertIsNone(w.tick(dt(2026, 12, 11, 20, 0)))

    def test_no_change_when_already_target(self):
        w, st = self.make("l", 700)
        self.assertIsNone(w.tick(dt(2026, 12, 11, 20, 0)))


class TestStoreAndParse(unittest.TestCase):
    def test_per_host_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            ppm.PowerPlanStore.save(dict(CFG, idle_minutes=7), p, "PC-A")
            ppm.PowerPlanStore.save(dict(CFG, idle_minutes=20), p, "PC-B")
            self.assertEqual(ppm.PowerPlanStore.load(p, "PC-A")["idle_minutes"], 7)
            self.assertEqual(ppm.PowerPlanStore.load(p, "PC-B")["idle_minutes"], 20)
            self.assertEqual(ppm.PowerPlanStore.load(p, "PC-C")["idle_minutes"], 10)  # 默认

    def test_plan_line_parse(self):
        m = ppm.PLAN_LINE_RE.search("电源方案 GUID: 40fa87db-f68a-4bb7-ac85-3791834820a3  (待机模式) *")
        self.assertEqual(m.group(1), "40fa87db-f68a-4bb7-ac85-3791834820a3")
        self.assertEqual(m.group(2), "待机模式")
        self.assertTrue(m.group(3))

    def test_vendor_settings(self):
        amd = {s[1] for s in ppm.build_lowpower_settings("amd")}
        intel = {s[1] for s in ppm.build_lowpower_settings("intel")}
        self.assertIn("PERFBOOSTMODE", amd)
        self.assertIn("PERFEPP1", intel)
        self.assertNotIn("PERFEPP1", amd)

    def test_active_guid_real(self):
        g = ppm.get_active_scheme_guid()
        self.assertIsNotNone(g)
        self.assertIn(g, [p["guid"] for p in ppm.list_plans()])


class TestOptimizer(unittest.TestCase):
    PF_BIG = {"vendor": "amd", "threads": 32, "laptop": True, "high_power_cpu": True, "hybrid": False, "dgpu": ["NVIDIA"], "gpus": []}
    PF_SMALL = {"vendor": "intel", "threads": 8, "laptop": True, "high_power_cpu": False, "hybrid": True, "dgpu": [], "gpus": []}

    def test_catalog_adaptive(self):
        big = {t["key"]: t for t in ppm.build_tweak_catalog(self.PF_BIG)}
        small = {t["key"]: t for t in ppm.build_tweak_catalog(self.PF_SMALL)}
        self.assertLess(big["cpu_max"]["eco"][0], small["cpu_max"]["eco"][0])   # 大核数节能限制更强
        self.assertNotIn("epp1", big)
        self.assertIn("epp1", small)                                              # Intel 混合架构额外项

    def test_not_extreme(self):
        for pf in (self.PF_BIG, self.PF_SMALL):
            keys = set()
            for t in ppm.build_tweak_catalog(pf):
                keys.add(t["key"])
                if t["key"] == "epp":
                    self.assertGreater(t["perf"][0], 0)       # 高性能不取 0
                    self.assertLess(t["eco"][0], 100)         # 节能不取 100
            # 已取消「睿频模式(boost)」和「无线网卡省电(wifi)」优化（含电池模式），防止 AMD 核显超时死锁
            self.assertNotIn("boost", keys)
            self.assertNotIn("wifi", keys)

    def test_advice_and_fmt(self):
        self.assertTrue(ppm.platform_advice(self.PF_BIG))
        tw = {"labels": ppm.BOOST_LABELS}
        self.assertEqual(ppm.fmt_value(tw, 3), "高效启用")
        self.assertEqual(ppm.fmt_value({"unit": "%"}, 50), "50%")

    def test_real_platform_and_values(self):
        pf = ppm.detect_platform()
        self.assertIn(pf["vendor"], ("amd", "intel", "other"))
        cat = ppm.build_tweak_catalog(pf)
        cur = ppm.read_current_values(ppm.get_active_scheme_guid(), cat)
        self.assertIsNotNone(cur["cpu_max"])


class TestConservationMode(unittest.TestCase):
    def test_desktop_no_battery_unsupported(self):
        st = ppm.get_conservation_mode(has_battery_fn=lambda: False, ioctl_fn=lambda x: 0x20)
        self.assertFalse(st["supported"])
        self.assertIn("无电池", st["reason"])

    def test_non_lenovo_laptop_unsupported(self):
        st = ppm.get_conservation_mode(has_battery_fn=lambda: True, ioctl_fn=lambda x: None)
        self.assertFalse(st["supported"])
        self.assertIn("EnergyDrv", st["reason"])
        ok, msg = ppm.set_conservation_mode(True, has_battery_fn=lambda: True, ioctl_fn=lambda x: None)
        self.assertFalse(ok)

    def test_lenovo_toggle_on_and_off(self):
        reg = {"val": 0x10860a04}
        def fake_ioctl(cmd):
            if cmd == 0xFF:
                return reg["val"]
            if cmd == 0x03:
                reg["val"] |= (1 << 5)
                return 0
            if cmd == 0x05:
                reg["val"] &= ~(1 << 5)
                return 0
            return None

        self.assertFalse(ppm.get_conservation_mode(lambda: True, fake_ioctl)["enabled"])
        ok, _ = ppm.set_conservation_mode(True, lambda: True, fake_ioctl)
        self.assertTrue(ok)
        self.assertTrue(ppm.get_conservation_mode(lambda: True, fake_ioctl)["enabled"])
        ok2, _ = ppm.set_conservation_mode(False, lambda: True, fake_ioctl)
        self.assertTrue(ok2)
        self.assertFalse(ppm.get_conservation_mode(lambda: True, fake_ioctl)["enabled"])


class TestBackupDedupAndCleanup(unittest.TestCase):
    def test_dedup_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            orig_dir = ppm.PowerPlanStore.backup_dir
            ppm.PowerPlanStore.backup_dir = classmethod(lambda cls: bdir)
            try:
                g = ppm.get_active_scheme_guid()
                p1 = ppm.backup_plan(g, "待机模式", "创建低功耗计划前自动备份", dedup_if_same=True)
                p2 = ppm.backup_plan(g, "待机模式", "创建低功耗计划前自动备份", dedup_if_same=True)
                self.assertIsNotNone(p1)
                self.assertEqual(p1, p2)  # 自动去重，不生成第二份
                self.assertEqual(len(ppm.list_backups()), 1)

                # 手动制造一条旧时间重复记录验证清理
                old = bdir / "20260101_000000_dup.snap.json"
                data = json.loads(Path(p1).read_text(encoding="utf-8"))
                data["time"] = "20260101_000000"
                data["file"] = old.name
                old.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(len(ppm.list_backups()), 2)
                self.assertEqual(ppm.cleanup_duplicate_backups(), 1)
                self.assertEqual(len(ppm.list_backups()), 1)
                self.assertTrue(ppm.delete_backup(str(p1)))
                self.assertEqual(len(ppm.list_backups()), 0)
            finally:
                ppm.PowerPlanStore.backup_dir = orig_dir

    def test_cleanup_preserves_distinct_pow_same_note(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            orig_dir = ppm.PowerPlanStore.backup_dir
            ppm.PowerPlanStore.backup_dir = classmethod(lambda cls: bdir)
            try:
                # 同一 GUID + 相同 note，但内容不同的 .pow 绝不能被误删
                f1 = bdir / "20261211_100000_abcd1234.pow"
                f2 = bdir / "20261211_110000_abcd1234.pow"
                f3 = bdir / "20261211_120000_abcd1234.pow"
                f1.write_bytes(b"POW-CONTENT-V1")
                f2.write_bytes(b"POW-CONTENT-V2")
                f3.write_bytes(b"POW-CONTENT-V2")
                for fp, ts in ((f1, "20261211_100000"), (f2, "20261211_110000"), (f3, "20261211_120000")):
                    meta = {"guid": "abcd1234-0000-0000-0000-000000000000", "name": "Balanced",
                            "time": ts, "note": "手动备份", "file": fp.name, "type": "pow"}
                    fp.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")
                removed = ppm.cleanup_duplicate_backups()
                self.assertEqual(removed, 1)  # 仅删除内容完全相同的旧 V2 (f2)，保留 V1 (f1) 与最新 V2 (f3)
                self.assertTrue(f1.exists())
                self.assertFalse(f2.exists())
                self.assertTrue(f3.exists())
            finally:
                ppm.PowerPlanStore.backup_dir = orig_dir


class TestAuditRegressions(unittest.TestCase):
    def test_cross_midnight_weekday_and_trade_calendar(self):
        # 周一至周五 22:00-02:00：周六 01:00 属于周五晚间窗口；周一 01:00 属于周日（非生效日）
        c = dict(CFG, high_perf_start="22:00", high_perf_end="02:00", high_perf_days=[0, 1, 2, 3, 4])
        self.assertTrue(ppm.in_high_perf_window(dt(2026, 12, 12, 1, 0), c))   # 周六 01:00 (周五延续)
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 14, 1, 0), c))  # 周一 01:00 (周日延续)
        # 启用交易日历后法定节假日（工作日休市）应跳过高性能窗口
        c_cal = dict(CFG, use_trade_calendar=True)
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 11, 10, 0), c_cal, is_trade_day_fn=lambda d: False))
        self.assertTrue(ppm.in_high_perf_window(dt(2026, 12, 11, 10, 0), c_cal, is_trade_day_fn=lambda d: True))

    def test_plan_line_re_parentheses_and_non_english(self):
        m1 = ppm.PLAN_LINE_RE.search("Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced (Custom)) *")
        self.assertIsNotNone(m1)
        self.assertEqual(m1.group(1), "381b4222-f694-41f0-9685-ff5bb260df2e")
        self.assertEqual(m1.group(2), "Balanced (Custom)")
        self.assertTrue(m1.group(3))

        m2 = ppm.PLAN_LINE_RE.search("GUID du mode de gestion de l'alimentation : 381b4222-f694-41f0-9685-ff5bb260df2e  (Équilibré) *")
        self.assertIsNotNone(m2)
        self.assertEqual(m2.group(2), "Équilibré")
        self.assertTrue(m2.group(3))

    def test_parse_powercfg_q_prefers_4space_values_over_6space_range(self):
        sample = (
            "  子组 GUID: 54533251-82be-4824-96c1-47b60b740d00  (处理器电源管理)\n"
            "    电源设置 GUID: bc5038f7-23e0-4960-96da-33abaf5935ec  (最大处理器状态)\n"
            "      最小可能设置: 0x00000000\n"
            "      最大可能设置: 0x00000064\n"
            "    当前交流电源设置索引: 0x00000046\n"
            "    当前直流电源设置索引: 0x0000003c\n"
        )
        parsed = ppm.parse_powercfg_q(sample)
        self.assertEqual(parsed["54533251-82be-4824-96c1-47b60b740d00"]["bc5038f7-23e0-4960-96da-33abaf5935ec"], [70, 60])

    def test_energy_drv_ioctl_handles_invalid_handle_safely_on_64bit(self):
        # 指向不存在的设备路径时，64 位 CreateFileW 必须正确命中 INVALID_HANDLE_VALUE 返回 None，绝不误操作 -1
        orig_path = ppm._ENERGY_DRV_PATH
        ppm._ENERGY_DRV_PATH = r"\\.\NonExistentEnergyDrvAuditTest999"
        try:
            self.assertIsNone(ppm._energy_drv_ioctl(0xFF))
        finally:
            ppm._ENERGY_DRV_PATH = orig_path

    def test_run_powercfg_elevated_rejects_disallowed_subcommand(self):
        self.assertEqual(ppm.run_powercfg_elevated(["/delete", "fake-guid"]), -1)
        self.assertEqual(ppm.run_powercfg_elevated([]), -1)

    def test_worker_stop_waits_before_restore_and_handles_uppercase_guid(self):
        events = []
        state = {"active": "LOW-GUID"}
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: state["active"],
            set_active=lambda g: (events.append(("set", g)), state.__setitem__("active", g)) or True,
        )
        w.cfg = dict(CFG, enabled=True, normal_guid="normal-guid", low_guid="low-guid", restore_normal_on_exit=True)
        w.wait = lambda ms=0: events.append(("wait", ms))
        w.requestInterruption = lambda: events.append(("interrupt",))
        w.stop()
        self.assertEqual(events, [("interrupt",), ("wait", 1500), ("set", "normal-guid")])


class TestMultiScheduleAndRuntimeState(unittest.TestCase):
    def test_lunch_eco_overrides_trading_day_normal(self):
        cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n-guid",
            low_guid="l-guid",
            schedules=[
                {
                    "id": "lunch",
                    "name": "午休节能",
                    "enabled": True,
                    "mode": "low",
                    "start": "11:30",
                    "end": "12:55",
                    "days": [0, 1, 2, 3, 4],
                    "skip_holidays": True,
                    "idle_minutes": 0,
                    "respect_input": False,
                    "plan_guid": "",
                },
                {
                    "id": "trade",
                    "name": "交易日高性能",
                    "enabled": True,
                    "mode": "normal",
                    "start": "08:00",
                    "end": "15:30",
                    "days": [0, 1, 2, 3, 4],
                    "skip_holidays": True,
                },
                {
                    "id": "wknd",
                    "name": "周末节能",
                    "enabled": True,
                    "mode": "low",
                    "start": "00:00",
                    "end": "00:00",
                    "days": [5, 6],
                    "idle_minutes": 0,
                    "respect_input": True,
                },
            ],
        )
        # 周五 10:00 命中交易日高性能
        self.assertTrue(ppm.in_high_perf_window(dt(2026, 12, 11, 10, 0), cfg, is_trade_day_fn=lambda d: True))
        self.assertEqual(ppm.decide_target(dt(2026, 12, 11, 10, 0), cfg, 9999, is_trade_day_fn=lambda d: True), "normal")
        # 周五 12:00 午休节能覆盖高性能（respect_input=False，即使刚有输入也切低功耗）
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 11, 12, 0), cfg, is_trade_day_fn=lambda d: True))
        self.assertEqual(ppm.decide_target(dt(2026, 12, 11, 12, 0), cfg, 0, is_trade_day_fn=lambda d: True), "low")
        # 周六 14:00 命中周末全天节能（respect_input=True：有输入保持常规，停手 >=15s 才切低功耗）
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 12, 14, 0), cfg, is_trade_day_fn=lambda d: False))
        self.assertEqual(ppm.decide_target(dt(2026, 12, 12, 14, 0), cfg, 0, is_trade_day_fn=lambda d: False), "normal")
        self.assertEqual(ppm.decide_target(dt(2026, 12, 12, 14, 0), cfg, 20, is_trade_day_fn=lambda d: False), "low")
        # 法定节假日（工作日休市）跳过高性能与午休规则，走时段外默认闲置规则
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 11, 10, 0), cfg, is_trade_day_fn=lambda d: False))
        self.assertEqual(ppm.decide_target(dt(2026, 12, 11, 12, 0), cfg, 5, is_trade_day_fn=lambda d: False), "normal")

    def test_weekend_review_normal_overrides_weekend_eco(self):
        cfg = dict(
            CFG,
            schedules=[
                {"name": "周末复盘", "enabled": True, "mode": "normal", "start": "09:00", "end": "12:00", "days": [5, 6]},
                {"name": "周末节能", "enabled": True, "mode": "low", "start": "00:00", "end": "00:00", "days": [5, 6], "idle_minutes": 0},
            ],
        )
        self.assertTrue(ppm.in_high_perf_window(dt(2026, 12, 12, 10, 30), cfg))
        self.assertEqual(ppm.decide_target(dt(2026, 12, 12, 10, 30), cfg, 9999), "normal")
        self.assertFalse(ppm.in_high_perf_window(dt(2026, 12, 12, 15, 0), cfg))
        self.assertEqual(ppm.decide_target(dt(2026, 12, 12, 15, 0), cfg, 0), "normal")
        self.assertEqual(ppm.decide_target(dt(2026, 12, 12, 15, 0), cfg, 20), "low")

    def test_lunch_eco_mouse_movement_wakes_back_to_normal(self):
        """复现 11:34 实机场景：午休节能 idle_minutes=0 + respect_input=True 时移动鼠标必须切回常规计划。"""
        state = {"active": "l", "idle": 0.3}
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: state["idle"],
            get_active=lambda: state["active"],
            set_active=lambda g: state.__setitem__("active", g) or True,
            write_state=lambda **kw: True,
        )
        w.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            idle_minutes=1,
            schedules=[
                {
                    "id": "lunch_eco",
                    "name": "午休节能",
                    "enabled": True,
                    "mode": "low",
                    "start": "11:30",
                    "end": "12:55",
                    "days": [0, 1, 2, 3, 4],
                    "skip_holidays": True,
                    "idle_minutes": 0,
                    "respect_input": True,
                    "plan_guid": "",
                }
            ],
        )
        # 正在移动鼠标（idle=0.3s）→ 必须切回常规计划
        self.assertEqual(w.tick(dt(2026, 12, 11, 11, 35)), "normal")
        self.assertEqual(state["active"], "n")
        # 停手 >=15s → 自动切回低功耗计划
        state["idle"] = 20.0
        self.assertEqual(w.tick(dt(2026, 12, 11, 11, 36)), "low")
        self.assertEqual(state["active"], "l")

    def test_worker_writes_runtime_state_only_on_change(self):
        writes = []
        state = {"active": "n"}
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: state["active"],
            set_active=lambda g: state.__setitem__("active", g) or True,
            write_state=lambda **kw: writes.append(kw) or True,
        )
        w.cfg = dict(CFG, enabled=True, normal_guid="n", low_guid="l")
        self.assertEqual(w.tick(dt(2026, 12, 11, 20, 0)), "low")
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["mode"], "low")
        # 稳定态再次 tick 不重复写盘
        self.assertIsNone(w.tick(dt(2026, 12, 11, 20, 1)))
        self.assertEqual(len(writes), 1)
        # 有输入切回常规时再次写入
        w._get_idle = lambda: 0
        self.assertEqual(w.tick(dt(2026, 12, 11, 20, 2)), "normal")
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[1]["mode"], "normal")

    def test_rule_specific_plan_guid_and_managed_set(self):
        state = {"active": "n"}
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 0,
            get_active=lambda: state["active"],
            set_active=lambda g: state.__setitem__("active", g) or True,
            write_state=lambda **kw: True,
        )
        w.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            schedules=[
                {
                    "name": "深度夜眠",
                    "enabled": True,
                    "mode": "low",
                    "start": "00:00",
                    "end": "00:00",
                    "days": [5, 6],
                    "idle_minutes": 0,
                    "respect_input": False,
                    "plan_guid": "special-eco",
                }
            ],
        )
        self.assertEqual(w.tick(dt(2026, 12, 12, 12, 0)), "low")
        self.assertEqual(state["active"], "special-eco")
        # 处于策略专用 GUID 且规则仍在列表中（如停用/切回常规窗口）时仍视为受管计划，不误判为手动计划
        w.cfg["schedules"][0]["enabled"] = False
        w._get_idle = lambda: 0
        self.assertEqual(w.tick(dt(2026, 12, 12, 12, 0)), "normal")

    @unittest.skipUnless(ppm._HAS_QT, "PyQt6 not available")
    def test_dialog_presets_and_save(self):
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "power_plan_config.json"
            orig_cfg_path = ppm.PowerPlanStore.config_path
            orig_list_plans = ppm.list_plans
            orig_list_backups = ppm.list_backups
            orig_active = ppm.get_active_scheme_guid
            orig_cons = ppm.get_conservation_mode
            ppm.PowerPlanStore.config_path = classmethod(lambda cls: cfg_path)
            ppm.list_plans = lambda: [{"guid": "g-norm", "name": "平衡", "active": True}, {"guid": "g-low", "name": "管理器-低功耗闲置", "active": False}]
            ppm.list_backups = lambda: []
            ppm.get_active_scheme_guid = lambda: "g-norm"
            ppm.get_conservation_mode = lambda: {"supported": False, "enabled": False, "reason": "test"}
            try:
                dlg = ppm.PowerPlanDialog(None)
                base_cnt = len(dlg._schedules)
                dlg._add_preset_schedule("lunch_eco")
                dlg._add_preset_schedule("weekend_eco")
                self.assertEqual(len(dlg._schedules), base_cnt + 2)
                self.assertEqual(dlg._schedules[0]["name"], "周末节能")
                self.assertEqual(dlg._schedules[1]["name"], "午休节能")
                self.assertTrue(dlg.chk_ignore_external.isChecked())
                self.assertFalse(dlg.chk_display_eco.isChecked())
                self.assertEqual(dlg.spn_display_eco_delay.value(), 2)
                self.assertTrue(dlg.chk_drop_60hz.isChecked())
                self.assertTrue(dlg.chk_release_shell.isChecked())
                self.assertFalse(dlg.chk_restart_explorer.isChecked())
                self.assertFalse(dlg.chk_allow_gpu_reset.isChecked())
                dlg.chk_ignore_external.setChecked(False)
                dlg.chk_display_eco.setChecked(True)
                dlg.spn_display_eco_delay.setValue(5)
                dlg.chk_restart_explorer.setChecked(True)
                dlg.chk_allow_gpu_reset.setChecked(True)
                dlg._save()
                saved = ppm.PowerPlanStore.load(cfg_path)
                self.assertEqual(len(saved["schedules"]), base_cnt + 2)
                self.assertFalse(saved["ignore_external_plan_switch"])
                self.assertTrue(saved["display_eco_enabled"])
                self.assertEqual(saved["display_eco_delay_minutes"], 5)
                self.assertTrue(saved["display_eco_restart_explorer"])
                self.assertTrue(saved["display_eco_allow_gpu_reset"])
                dlg.close()
                dlg.deleteLater()
                app.processEvents()
            finally:
                ppm.PowerPlanStore.config_path = orig_cfg_path
                ppm.list_plans = orig_list_plans
                ppm.list_backups = orig_list_backups
                ppm.get_active_scheme_guid = orig_active
                ppm.get_conservation_mode = orig_cons

    @unittest.skipUnless(ppm._HAS_QT, "PyQt6 not available")
    def test_power_plan_dialog_geometry_persistence(self):
        from PyQt6.QtWidgets import QApplication, QWidget
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            dpath = Path(td)
            orig_data_dir = ppm.PowerPlanStore.data_dir
            orig_list_plans = ppm.list_plans
            orig_list_backups = ppm.list_backups
            orig_active = ppm.get_active_scheme_guid
            orig_cons = ppm.get_conservation_mode
            ppm.PowerPlanStore.data_dir = classmethod(lambda cls: dpath)
            ppm.list_plans = lambda: [{"guid": "g-norm", "name": "平衡", "active": True}, {"guid": "g-low", "name": "管理器-低功耗闲置", "active": False}]
            ppm.list_backups = lambda: []
            ppm.get_active_scheme_guid = lambda: "g-norm"
            ppm.get_conservation_mode = lambda: {"supported": False, "enabled": False, "reason": "test"}
            try:
                # 1. 独立 JSON 兜底路径：调整大小与分割条后关闭，重开应准确恢复
                dlg1 = ppm.PowerPlanDialog(None)
                dlg1.resize(910, 620)
                dlg1.show()
                app.processEvents()
                dlg1.splitter.setSizes([360, 180])
                app.processEvents()
                dlg1.close()
                app.processEvents()
                dlg1.deleteLater()

                dlg2 = ppm.PowerPlanDialog(None)
                self.assertEqual(dlg2.width(), 910)
                self.assertEqual(dlg2.height(), 620)
                saved_geo = json.loads((dpath / "power_plan_dialog_geometry.json").read_text(encoding="utf-8"))
                host_entry = next(iter(saved_geo["machines"].values()))
                self.assertIn("PowerPlanDialog_splitter", host_entry)
                self.assertEqual(len(host_entry["PowerPlanDialog_splitter"]), 2)
                self.assertGreaterEqual(host_entry["PowerPlanDialog_splitter"][1], 60)
                dlg2.close()
                dlg2.deleteLater()
                app.processEvents()

                # 2. 宿主 bridge_dialog_geometry 路径
                saved_calls = []
                class _FakeHost(QWidget):
                    def load_window_position_qt(self, widget, name, default_width=800, default_height=600, preserve_default_position=True):
                        widget.resize(888, 666)
                        return (888, 666, 120, 120)
                    def save_window_position_qt_visual(self, widget, name, force=False):
                        saved_calls.append((name, widget.width(), widget.height(), force))

                host = _FakeHost()
                dlg3 = ppm.PowerPlanDialog(None, host)
                self.assertEqual(dlg3.width(), 888)
                self.assertEqual(dlg3.height(), 666)
                dlg3.resize(930, 700)
                dlg3.close()
                app.processEvents()
                self.assertTrue(any(c[0] == "PowerPlanDialog" and c[1] == 930 and c[2] == 700 for c in saved_calls))
                dlg3.deleteLater()
                host.deleteLater()
                app.processEvents()
            finally:
                ppm.PowerPlanStore.data_dir = orig_data_dir
                ppm.list_plans = orig_list_plans
                ppm.list_backups = orig_list_backups
                ppm.get_active_scheme_guid = orig_active
                ppm.get_conservation_mode = orig_cons


if __name__ == "__main__":
    unittest.main()
