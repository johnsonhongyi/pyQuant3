# -*- coding: utf-8 -*-
"""
测试路由器与 Clash 流量穿透分析及异常雷达模块 (ClashTrafficAnalyzer)：
1. 启动时默认强制从路由器同步最新数据 (force_remote=True)
2. 当日日志在 fetch_log_content 中绝不盲目复用旧缓存，始终优先拉取路由器最新数据
3. parse_and_analyze 精确提取 first_record_ts、latest_record_ts、latest_flow_ts、各分类 last_ts、各域名 last_ts 及 recent_events 倒序流水
4. UI 顶部状态胶囊、首页最新 5 条流水横幅、以及【⏱️ 最近实时流量流水】标签页正确展示数据同步时间与最新流量时间
5. 跨零点自动切换审计日期（例如从 2026-11-07 跨入 2026-11-08 时，点击『强制从路由同步』自动刷新日期列表并切到 2026-11-08）
6. 全表支持点击表头或快捷按钮按【总流量、请求连接数、最新流量时间】进行精确数值/时间排序（NumericSortTableWidgetItem，杜绝 "56.14 MB" > "10.37 GB" 的字典序错误）
"""

import os
import sys
import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if app_root not in sys.path:
    sys.path.insert(0, app_root)
webtools_dir = os.path.join(app_root, "webTools")
if webtools_dir not in sys.path:
    sys.path.insert(0, webtools_dir)

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication
from window_manager.clash_traffic_analyzer import (
    ClashTrafficEngine,
    ClashTrafficAnalyzerDialog,
    NumericSortTableWidgetItem,
)

app = QApplication.instance()
if not app:
    app = QApplication(sys.argv)


SAMPLE_TSV = "\n".join([
    "2026-11-07T09:15:01+0800\t192.168.50.184\tsg.tgalileo.com\t43.156.86.223\t443\t10240\t2048\tDIRECT",
    "2026-11-07T16:58:01+0800\t192.168.50.184\tchatgpt.com\t172.64.155.209\t443\t524288\t65536\tUS-Fixed-01>OpenAI",
    "2026-11-07T20:55:11+0800\t#TOTAL\t-\t-\t-\t46649\t1127503\t-",
    "2026-11-07T23:22:52+0800\t192.168.50.184\tdaily-cloudcode-pa.googleapis.com\t172.217.118.4\t443\t1048576\t262144\tUS-Fixed-01>Google",
    "2026-11-07T23:24:10+0800\t192.168.50.184\toffice.microsoft.com\t20.190.159.4\t443\t32768\t4096\tDIRECT",
])


class TestClashTrafficAnalyzerSyncAndTimestamps(unittest.TestCase):
    """测试异常雷达自动同步、跨日自动切换、流量排序、同步时间与最新流量时间展示"""

    def test_parse_and_analyze_extracts_timestamps_and_recent_flows(self):
        """验证解析器提取最新流量时间、分类最新时间与倒序最近流量流水"""
        res = ClashTrafficEngine.parse_and_analyze(SAMPLE_TSV)
        self.assertEqual(res["first_record_ts"], "2026-11-07T09:15:01+0800")
        self.assertEqual(res["latest_flow_ts"], "2026-11-07T23:24:10+0800")
        self.assertEqual(res["total_flow_records"], 4)

        # 验证最近流水按时间倒序排列（最新的一条排第 0 项）
        recent = res["recent_events"]
        self.assertEqual(len(recent), 4)
        self.assertEqual(recent[0]["domain"], "office.microsoft.com")
        self.assertEqual(recent[0]["ts"], "2026-11-07T23:24:10+0800")
        self.assertEqual(recent[1]["domain"], "daily-cloudcode-pa.googleapis.com")
        self.assertEqual(recent[1]["ts"], "2026-11-07T23:22:52+0800")

        # 验证分类与域名的最新时间
        ag_cat = res["categories"]["Google Cloud Code & Antigravity"]
        self.assertEqual(ag_cat["last_ts"], "2026-11-07T23:22:52+0800")
        dom_item = res["domain_map"]["daily-cloudcode-pa.googleapis.com"]
        self.assertEqual(dom_item[7], "2026-11-07T23:22:52+0800")

    def test_today_fetch_always_bypasses_stale_local_cache(self):
        """验证查询当日日志时即使 force_remote=False 也会强制请求路由器，不盲目返回过期本地缓存"""
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        clean_today = today_str.replace("-", "")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            cache_file = tmp_path / f"traffic-{clean_today}.tsv"
            cache_file.write_text("stale_cached_line\n", encoding="utf-8")

            with patch.object(ClashTrafficEngine, "get_cache_dir", return_value=tmp_path):
                mock_proc = MagicMock(returncode=0, stdout=SAMPLE_TSV)
                with patch("subprocess.run", return_value=mock_proc) as mock_run:
                    content, desc = ClashTrafficEngine.fetch_log_content(today_str, force_remote=False)
                    mock_run.assert_called_once()
                    self.assertIn("路由器实时同步", desc)
                    self.assertIn("2026-11-07T23:24:10+0800", content)

    def test_dialog_displays_sync_time_and_latest_flow_time(self):
        """验证 UI 弹窗启动时触发远程同步，并在顶部胶囊、分类表、最近流水表中展示最新时间"""
        with patch.object(ClashTrafficEngine, "check_clash_api_status", return_value={"online": True, "version": "test"}):
            with patch.object(ClashTrafficEngine, "get_available_dates", return_value=["2026-11-07"]):
                with patch.object(ClashTrafficAnalyzerDialog, "fetch_data") as mock_fetch:
                    dlg = ClashTrafficAnalyzerDialog()
                    mock_fetch.assert_called_once_with(force_remote=True, trigger_collect=True)

                    parsed = ClashTrafficEngine.parse_and_analyze(SAMPLE_TSV)
                    parsed["source_desc"] = "路由器实时同步 (/tmp/mnt/WD1T/ac86u-recovery/clash-traffic/traffic-20261107.tsv)"
                    parsed["date_str"] = "2026-11-07"
                    parsed["sync_time_str"] = "2026-11-07 23:25:00"
                    dlg._on_data_loaded(parsed)

                    # 1. 顶部状态胶囊同时显示同步时间与最新流量时间
                    meta_txt = dlg.lbl_sync_meta.text()
                    self.assertIn("2026-11-07 23:25:00", meta_txt)
                    self.assertIn("2026-11-07 23:24:10", meta_txt)

                    # 2. 首页顶部横幅显示最近活跃连接域名与时刻
                    banner_txt = dlg.lbl_latest_flows_banner.text()
                    self.assertIn("2026-11-07 23:24:10", banner_txt)
                    self.assertIn("office.microsoft.com", banner_txt)
                    self.assertIn("daily-cloudcode-pa.googleapis.com", banner_txt)

                    # 3. 最近实时流量流水表第一行即最新一条 (23:24:10)
                    self.assertEqual(dlg.table_recent.rowCount(), 4)
                    self.assertEqual(dlg.table_recent.item(0, 0).text(), "2026-11-07 23:24:10")
                    self.assertEqual(dlg.table_recent.item(0, 2).text(), "office.microsoft.com")
                    dlg.close()

    def test_midnight_rollover_automatically_switches_to_new_today(self):
        """验证跨零点后（如从 2026-11-07 跨入 2026-11-08）点击刷新自动将日期下拉框更新并切换到最新当天"""
        with patch.object(ClashTrafficEngine, "check_clash_api_status", return_value={"online": True, "version": "test"}):
            with patch.object(ClashTrafficEngine, "get_available_dates", return_value=["2026-11-07"]):
                with patch.object(ClashTrafficAnalyzerDialog, "fetch_data"):
                    dlg = ClashTrafficAnalyzerDialog()
                    dlg._last_known_today = "2026-11-07"
                    self.assertEqual(dlg.combo_date.currentText(), "2026-11-07")

                    # 模拟跨零点进入今日，且路由器已生成今日日志
                    today_str = datetime.date.today().strftime("%Y-%m-%d")
                    with patch.object(ClashTrafficEngine, "get_available_dates", return_value=[today_str, "2026-11-07"]):
                        with patch.object(dlg, "fetch_data") as mock_fetch_after:
                            dlg.on_manual_sync_clicked()
                            self.assertEqual(dlg.combo_date.currentText(), today_str)
                            mock_fetch_after.assert_called_once_with(force_remote=True, trigger_collect=True)
                    dlg.close()

    def test_numeric_table_sorting_by_traffic_conns_and_time(self):
        """验证 NumericSortTableWidgetItem 与表格按总流量、连接数、最新时间排序不会出现字典序错乱"""
        item_gb = NumericSortTableWidgetItem("10.37 GB", 10.37 * (1024 ** 3))
        item_mb = NumericSortTableWidgetItem("56.14 MB", 56.14 * (1024 ** 2))
        self.assertTrue(item_mb < item_gb)

        with patch.object(ClashTrafficEngine, "check_clash_api_status", return_value={"online": True, "version": "test"}):
            with patch.object(ClashTrafficEngine, "get_available_dates", return_value=["2026-11-07"]):
                with patch.object(ClashTrafficAnalyzerDialog, "fetch_data"):
                    dlg = ClashTrafficAnalyzerDialog()
                    parsed = ClashTrafficEngine.parse_and_analyze(SAMPLE_TSV)
                    parsed["source_desc"] = "test"
                    parsed["date_str"] = "2026-11-07"
                    parsed["sync_time_str"] = "2026-11-07 23:25:00"
                    dlg._on_data_loaded(parsed)

                    # 按总流量降序：Google Cloud Code (1.25MB) > OpenAI (576KB) > 国内直连 (48KB)
                    dlg.table_category.sortItems(1, Qt.SortOrder.DescendingOrder)
                    self.assertEqual(dlg.table_category.item(0, 0).text(), "Google Cloud Code & Antigravity")
                    self.assertEqual(dlg.table_category.item(1, 0).text(), "OpenAI (ChatGPT主接口)")

                    # 按连接数降序：国内直连 (2次) > Google Cloud Code (1次)
                    dlg.table_category.sortItems(3, Qt.SortOrder.DescendingOrder)
                    self.assertEqual(dlg.table_category.item(0, 0).text(), "国内直连 (DIRECT)")

                    # 按最新流量时间降序：国内直连 (23:24:10) > Google Cloud Code (23:22:52) > OpenAI (16:58:01)
                    dlg.table_category.sortItems(4, Qt.SortOrder.DescendingOrder)
                    self.assertEqual(dlg.table_category.item(0, 0).text(), "国内直连 (DIRECT)")
                    self.assertEqual(dlg.table_category.item(1, 0).text(), "Google Cloud Code & Antigravity")
                    dlg.close()

    def test_dialog_has_minimize_maximize_and_independent_taskbar_entry(self):
        """验证异常雷达弹窗具备最小化/最大化按钮及独立任务栏窗口属性 (parentWidget 为 None)"""
        with patch.object(ClashTrafficEngine, "check_clash_api_status", return_value={"online": True, "version": "test"}):
            with patch.object(ClashTrafficEngine, "get_available_dates", return_value=["2026-11-08"]):
                with patch.object(ClashTrafficAnalyzerDialog, "fetch_data"):
                    dummy_owner = MagicMock()
                    dlg = ClashTrafficAnalyzerDialog(parent=dummy_owner)
                    # OS 级 parentWidget 必须为 None，确保当主界面隐藏在托盘时异常雷达仍在任务栏独立显示图标
                    self.assertIsNone(dlg.parentWidget())
                    self.assertIs(dlg._owner_window, dummy_owner)

                    flags = dlg.windowFlags()
                    self.assertTrue(bool(flags & Qt.WindowType.WindowMinimizeButtonHint))
                    self.assertTrue(bool(flags & Qt.WindowType.WindowMaximizeButtonHint))
                    self.assertTrue(bool(flags & Qt.WindowType.WindowCloseButtonHint))
                    self.assertTrue(hasattr(dlg, "btn_minimize"))
                    dlg.close()


if __name__ == "__main__":
    unittest.main()
