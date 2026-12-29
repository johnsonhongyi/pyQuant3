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

    def test_low_power_high_interrupt_alert_with_top_procs_and_cooldown(self):
        from unittest import mock

        now = {"t": 100.0}
        intr_val = {"v": None}
        cpu_snap = {"v": None}
        logs = []
        popups = []

        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: "l",
            set_active=lambda g: True,
            interrupt_reader=lambda: intr_val["v"],
            proc_cpu_sampler=lambda: cpu_snap["v"],
        )
        w.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            interrupt_alert_enabled=True,
            interrupt_alert_threshold=5000,
            cpu_alert_pct=80.0,
            interrupt_alert_consecutive=3,
            interrupt_alert_cooldown_sec=3600.0,
            interrupt_alert_autoclose_sec=12,
        )
        w.status_msg.connect(logs.append)
        w.interrupt_alert.connect(lambda t, m, s: popups.append((t, m, s)))
        night = dt(2026, 12, 11, 20, 0)

        with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
            # 首次进入低功耗，未满 60s 静默期不采样
            w.tick(night)
            self.assertEqual(popups, [])
            # 满 60s 后首次基线采样（返回 None）
            now["t"] = 161.0
            w.tick(night)
            self.assertEqual(popups, [])
            # 连续 2 次高中断仍不告警
            intr_val["v"] = 6800.0
            cpu_snap["v"] = (95.5, [("MsMpEng.exe", 6920, 52.3, 570.0), ("ProcessLasso.exe", 10500, 18.2, 20.0)])
            for t in (222.0, 283.0):
                now["t"] = t
                w.tick(night)
            self.assertEqual(popups, [])
            # 第 3 次触发红色日志 + 自动关闭弹窗，含高占用进程
            now["t"] = 344.0
            w.tick(night)
            self.assertEqual(len(popups), 1)
            self.assertEqual(popups[0][2], 12)
            self.assertIn("MsMpEng.exe", popups[0][1])
            self.assertIn("6,800/s", popups[0][1])
            self.assertTrue(any(ppm.INTERRUPT_ALERT_TAG in msg and "MsMpEng.exe(6920)" in msg for msg in logs))
            # 触发后自动进入 backoff（15 分钟延迟复检），期间不调用采样器
            self.assertEqual(w._anomaly_state, "backoff")
            for t in (405.0, 466.0, 527.0):
                now["t"] = t
                w.tick(night)
            self.assertEqual(len(popups), 1)
            # 15 分钟后延迟复检：若仍异常，记录红字日志但冷却期内不重复弹窗，且退避到 30 分钟
            now["t"] = 344.0 + 901.0
            w.tick(night)
            self.assertEqual(len(popups), 1)
            self.assertEqual(len(logs), 2)
            self.assertEqual(w._anomaly_backoff_rounds, 2)
            # 30 分钟后再复检恢复正常 → 立即进入 stopped 停止持续监测
            intr_val["v"] = 1400.0
            cpu_snap["v"] = (4.0, [])
            now["t"] = 344.0 + 901.0 + 1801.0
            w.tick(night)
            self.assertEqual(w._anomaly_state, "stopped")
            # 唤醒回常规模式重置完整状态机
            w._get_idle = lambda: 1
            now["t"] = 344.0 + 901.0 + 1806.0
            w.tick(night)
            self.assertEqual(w._anomaly_state, "active")
            self.assertEqual(w._anomaly_streak, 0)
            self.assertEqual(w._anomaly_backoff_rounds, 0)

    def test_low_power_monitor_stops_after_stable_and_caps_backoff(self):
        from unittest import mock

        calls = {"n": 0}
        def reader():
            calls["n"] += 1
            return 1400.0

        now = {"t": 100.0}
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: "l",
            set_active=lambda g: True,
            interrupt_reader=reader,
            proc_cpu_sampler=lambda: (3.0, []),
        )
        w.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            interrupt_alert_stable_checks=3,
            interrupt_alert_max_checks=5,
            interrupt_alert_backoff_sec=900.0,
            interrupt_alert_max_backoff_rounds=2,
        )
        night = dt(2026, 12, 11, 20, 0)
        with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
            # 连续 3 次健康采样后立即进入 stopped
            for t in (100.0, 161.0, 222.0, 283.0):
                now["t"] = t
                w.tick(night)
            self.assertEqual(w._anomaly_state, "stopped")
            self.assertEqual(calls["n"], 3)
            # 此后数小时不再调用采样器
            for t in (344.0, 1200.0, 7200.0):
                now["t"] = t
                w.tick(night)
            self.assertEqual(calls["n"], 3)

        # 测试持续异常在达到 max_backoff_rounds 后彻底 stopped
        now2 = {"t": 100.0}
        w2 = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: "l",
            set_active=lambda g: True,
            interrupt_reader=lambda: 7000.0,
            proc_cpu_sampler=lambda: (100.0, [("bad.exe", 99, 95.0, 200.0)]),
        )
        w2.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            interrupt_alert_consecutive=2,
            interrupt_alert_backoff_sec=900.0,
            interrupt_alert_backoff_max_sec=1800.0,
            interrupt_alert_max_backoff_rounds=2,
        )
        with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now2["t"]):
            for t in (100.0, 161.0, 222.0):
                now2["t"] = t
                w2.tick(night)
            self.assertEqual(w2._anomaly_state, "backoff")
            self.assertEqual(w2._anomaly_backoff_rounds, 1)
            now2["t"] = 222.0 + 901.0
            w2.tick(night)
            self.assertEqual(w2._anomaly_backoff_rounds, 2)
            now2["t"] = 222.0 + 901.0 + 1801.0
            w2.tick(night)
            self.assertEqual(w2._anomaly_state, "stopped")

    def test_low_power_high_cpu_alone_triggers_alert(self):
        from unittest import mock

        now = {"t": 100.0}
        popups = []
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: "l",
            set_active=lambda g: True,
            interrupt_reader=lambda: 1500.0,
            proc_cpu_sampler=lambda: (125.0, [("TdxW.exe", 4200, 110.0, 450.0)]),
        )
        w.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            interrupt_alert_consecutive=2,
            cpu_alert_pct=80.0,
        )
        w.interrupt_alert.connect(lambda t, m, s: popups.append((t, m, s)))
        night = dt(2026, 12, 11, 20, 0)
        with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
            w.tick(night)
            now["t"] = 161.0
            w.tick(night)
            now["t"] = 222.0
            w.tick(night)
        self.assertEqual(len(popups), 1)
        self.assertIn("TdxW.exe", popups[0][1])
        self.assertIn("125.0%单核", popups[0][1])

    def test_low_power_dwm_auto_restart_recovers_without_alert(self):
        from unittest import mock

        now = {"t": 100.0}
        logs, popups, restarts = [], [], []
        snap = {"intr": 9000.0, "cpu": 92.0, "procs": [("dwm.exe", 3652, 85.0, 366.0)]}

        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: "l",
            set_active=lambda g: True,
            interrupt_reader=lambda: snap["intr"],
            proc_cpu_sampler=lambda: (snap["cpu"], list(snap["procs"])),
            dwm_restart_fn=lambda: restarts.append(now["t"]) or (True, "ok"),
            dwm_task_available_fn=lambda: True,
        )
        w.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            interrupt_alert_enabled=True,
            interrupt_alert_threshold=5000,
            cpu_alert_pct=80.0,
            interrupt_alert_consecutive=3,
            dwm_auto_restart_enabled=True,
            dwm_auto_restart_cpu_pct=20.0,
            dwm_auto_restart_verify_delay_sec=45.0,
        )
        w.status_msg.connect(logs.append)
        w.interrupt_alert.connect(lambda t, m, s: popups.append((t, m, s)))
        night = dt(2026, 12, 30, 1, 45)
        with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
            w.tick(night)
            for t in (161.0, 222.0, 283.0):
                now["t"] = t
                w.tick(night)
            self.assertEqual(len(restarts), 1)
            self.assertEqual(w._anomaly_state, "verifying_dwm")
            self.assertEqual(popups, [])
            self.assertFalse(any(ppm.INTERRUPT_ALERT_TAG in m for m in logs))
            # 恢复前（<45s）不提前采样
            now["t"] = 300.0
            w.tick(night)
            self.assertEqual(w._anomaly_state, "verifying_dwm")
            # 45s 后恢复正常 → 绿字确认、不告警、直接停测
            snap["intr"] = 1800.0
            snap["cpu"] = 6.0
            snap["procs"] = [("ProcessLasso.exe", 98220, 1.0, 60.0)]
            now["t"] = 330.0
            w.tick(night)
            self.assertEqual(w._anomaly_state, "stopped")
            self.assertEqual(popups, [])
            self.assertFalse(any(ppm.INTERRUPT_ALERT_TAG in m for m in logs))
            self.assertTrue(any("已恢复正常" in m for m in logs))

    def test_low_power_dwm_auto_restart_still_bad_alerts_once_no_loop(self):
        from unittest import mock

        now = {"t": 100.0}
        logs, popups, restarts = [], [], []
        w = ppm.PowerPlanWorker(
            None,
            get_idle=lambda: 700,
            get_active=lambda: "l",
            set_active=lambda g: True,
            interrupt_reader=lambda: 9500.0,
            proc_cpu_sampler=lambda: (90.0, [("dwm.exe", 3652, 82.0, 360.0)]),
            dwm_restart_fn=lambda: restarts.append(now["t"]) or (True, "ok"),
            dwm_task_available_fn=lambda: True,
        )
        w.cfg = dict(
            CFG,
            enabled=True,
            normal_guid="n",
            low_guid="l",
            interrupt_alert_enabled=True,
            interrupt_alert_consecutive=3,
            dwm_auto_restart_enabled=True,
            dwm_auto_restart_cpu_pct=20.0,
            dwm_auto_restart_verify_delay_sec=45.0,
            interrupt_alert_backoff_sec=900.0,
            interrupt_alert_cooldown_sec=3600.0,
        )
        w.status_msg.connect(logs.append)
        w.interrupt_alert.connect(lambda t, m, s: popups.append((t, m, s)))
        night = dt(2026, 12, 30, 1, 45)
        with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
            w.tick(night)
            for t in (161.0, 222.0, 283.0):
                now["t"] = t
                w.tick(night)
            self.assertEqual(len(restarts), 1)
            self.assertEqual(w._anomaly_state, "verifying_dwm")
            # 45s 后仍异常 → 发红字+弹窗，进 backoff，不再重启第二次
            now["t"] = 330.0
            w.tick(night)
            self.assertEqual(w._anomaly_state, "backoff")
            self.assertEqual(len(popups), 1)
            self.assertIn("自动重启复检后仍检测到异常", popups[0][1])
            self.assertEqual(len(restarts), 1)
            # 唤醒回常规重置 _dwm_auto_restart_done_in_low
            w._get_idle = lambda: 1
            now["t"] = 400.0
            w.tick(night)
            self.assertFalse(w._dwm_auto_restart_done_in_low)

    def test_low_power_dwm_auto_restart_skips_non_dwm_and_rdp_active(self):
        from unittest import mock

        restarts = []
        class _RdpEco:
            def is_in_remote_session(self): return True
            def is_in_switch_grace(self, now_mono=None): return False
            def is_auto_switched_to_internal(self): return False

        for procs, eco in (
            ([("MsMpEng.exe", 6920, 80.0, 500.0)], None),
            ([("dwm.exe", 3652, 10.0, 100.0)], None),
            ([("dwm.exe", 3652, 85.0, 360.0)], _RdpEco()),
        ):
            now = {"t": 100.0}
            popups = []
            w = ppm.PowerPlanWorker(
                None,
                get_idle=lambda: 700,
                get_active=lambda: "l",
                set_active=lambda g: True,
                display_eco=eco,
                interrupt_reader=lambda: 9000.0,
                proc_cpu_sampler=lambda p=procs: (90.0, list(p)),
                dwm_restart_fn=lambda: restarts.append(1) or (True, "ok"),
                dwm_task_available_fn=lambda: True,
            )
            w.cfg = dict(
                CFG,
                enabled=True,
                normal_guid="n",
                low_guid="l",
                interrupt_alert_enabled=True,
                interrupt_alert_consecutive=2,
                dwm_auto_restart_enabled=True,
                dwm_auto_restart_cpu_pct=20.0,
            )
            w.interrupt_alert.connect(lambda t, m, s, pp=popups: pp.append((t, m, s)))
            night = dt(2026, 12, 30, 1, 45)
            with mock.patch.object(ppm.time, "monotonic", side_effect=lambda: now["t"]):
                w.tick(night)
                for t in (161.0, 222.0):
                    now["t"] = t
                    w.tick(night)
            self.assertEqual(len(popups), 1)
        self.assertEqual(restarts, [])

    def test_process_cpu_snapshot_monitor_delta(self):
        from types import SimpleNamespace
        from unittest import mock

        mon = ppm._ProcessCpuSnapshotMonitor(top_n=2)
        p1 = SimpleNamespace(info={"pid": 0, "name": "Idle", "create_time": 0.0, "cpu_times": SimpleNamespace(user=999.0, system=0.0), "memory_info": SimpleNamespace(rss=0)})
        p2_a = SimpleNamespace(info={"pid": 101, "name": "a.exe", "create_time": 10.0, "cpu_times": SimpleNamespace(user=1.0, system=0.5), "memory_info": SimpleNamespace(rss=100 * 1024 * 1024)})
        p2_b = SimpleNamespace(info={"pid": 101, "name": "a.exe", "create_time": 10.0, "cpu_times": SimpleNamespace(user=13.0, system=0.5), "memory_info": SimpleNamespace(rss=100 * 1024 * 1024)})
        with mock.patch.object(mon, "_collect_nt", return_value=None), \
             mock.patch("psutil.process_iter", return_value=[p1, p2_a]):
            self.assertIsNone(mon.sample(now_mono=100.0))
        with mock.patch.object(mon, "_collect_nt", return_value=None), \
             mock.patch("psutil.process_iter", return_value=[p1, p2_b]):
            res = mon.sample(now_mono=160.0)
        self.assertIsNotNone(res)
        total_pct, top = res
        self.assertAlmostEqual(total_pct, 20.0, places=1)
        self.assertEqual(top[0][0], "a.exe")
        self.assertEqual(top[0][1], 101)
        self.assertAlmostEqual(top[0][2], 20.0, places=1)
        self.assertAlmostEqual(top[0][3], 100.0, places=1)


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
        amd_list = ppm.build_lowpower_settings("amd")
        amd = {s[1] for s in amd_list}
        intel = {s[1] for s in ppm.build_lowpower_settings("intel")}
        self.assertIn("PERFBOOSTMODE", amd)
        self.assertIn("PERFEPP1", intel)
        self.assertNotIn("PERFEPP1", amd)
        # 仅独立低功耗方案启用 Wi-Fi「中等节能」(2，不断网；切回常规方案自动恢复 AC=0)
        wifi_row = next(s for s in amd_list if s[1] == "12bbebe6-58d6-4636-95bb-3217ef867c1a")
        self.assertEqual((wifi_row[2], wifi_row[3]), (2, 2))
        no_wifi = {s[1] for s in ppm.build_lowpower_settings("amd", wifi_power_save=False)}
        self.assertNotIn("12bbebe6-58d6-4636-95bb-3217ef867c1a", no_wifi)

    def test_create_or_update_lowpower_syncs_videoidle_from_base(self):
        from unittest import mock

        captured = {}
        with mock.patch.object(ppm, "list_plans", return_value=[{"guid": "low-guid", "name": ppm.LOW_PLAN_NAME}]), \
             mock.patch.object(ppm, "get_setting_values", return_value=[180, 300]), \
             mock.patch.object(ppm, "detect_cpu_vendor", return_value="amd"), \
             mock.patch.object(ppm, "apply_settings_to_plan", side_effect=lambda g, s: captured.update({"guid": g, "settings": s}) or {"applied": ["ok"], "skipped": []}):
            guid, res = ppm.create_or_update_lowpower_plan("normal-guid", 50)
        self.assertEqual(guid, "low-guid")
        self.assertEqual(res["applied"], ["ok"])
        vid = next(s for s in captured["settings"] if s[1] == "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e")
        self.assertEqual((vid[2], vid[3]), (180, 300))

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
