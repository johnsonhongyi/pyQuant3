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
        self.assertEqual(ppm.decide_target(night, dict(CFG, idle_minutes=0), 0), "low")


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
        w, st = self.make("other", 700)
        self.assertIsNone(w.tick(dt(2026, 12, 11, 20, 0)))
        self.assertEqual(st["active"], "other")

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


if __name__ == "__main__":
    unittest.main()
