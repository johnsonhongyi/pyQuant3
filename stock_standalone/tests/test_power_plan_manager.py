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
            for t in ppm.build_tweak_catalog(pf):
                if t["key"] == "epp":
                    self.assertGreater(t["perf"][0], 0)       # 高性能不取 0
                    self.assertLess(t["eco"][0], 100)         # 节能不取 100
                if t["key"] == "wifi":
                    self.assertLess(t["eco"][0], 3)           # 7x24 不用网卡最大节电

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


if __name__ == "__main__":
    unittest.main()
