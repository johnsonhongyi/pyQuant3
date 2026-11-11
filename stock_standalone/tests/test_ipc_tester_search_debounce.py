import os
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import unittest
from unittest.mock import MagicMock

# 确保在无显示器环境使用 offscreen
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PyQt6.QtWidgets import QApplication

app = QApplication.instance()
if not app:
    app = QApplication(sys.argv)

from ats.ui.ipc_tester_gui import IPCTesterGUI

class TestIPCTesterSearch(unittest.TestCase):
    def setUp(self):
        self.gui = IPCTesterGUI()

    def test_search_debounce_and_enter(self):
        # 1. 验证定时器存在且为单次
        self.assertTrue(hasattr(self.gui, '_search_debounce_timer'))
        self.assertTrue(self.gui._search_debounce_timer.isSingleShot())
        
        # 2. 模拟输入文本 -> 应该启动 6000ms 定时器
        self.gui.txt_search.setText("300058")
        self.assertTrue(self.gui._search_debounce_timer.isActive())
        self.assertEqual(self.gui._search_debounce_timer.interval(), 6000)

        # 3. 模拟敲击回车 -> 应该立即停止定时器并触发过滤
        self.gui._apply_combined_filter = MagicMock()
        self.gui._on_search_enter_pressed()
        self.assertFalse(self.gui._search_debounce_timer.isActive())
        self.gui._apply_combined_filter.assert_called_once()

        # 4. 模拟重置 -> 定时器停止
        self.gui.txt_search.setText("test")
        self.assertTrue(self.gui._search_debounce_timer.isActive())
        self.gui._reset_all_filters()
        self.assertFalse(self.gui._search_debounce_timer.isActive())
        self.assertEqual(self.gui.txt_search.text(), "")

    def test_diagnose_300058_tab_display(self):
        import pandas as pd
        mock_df = pd.DataFrame([{
            'code': '300058',
            'name': '蓝色光标',
            'close': 8.50,
            'nclose': 8.45,
            'vwap_cum_2d': 8.40,
            'vwap_cum_3d': 8.35,
            'vwap_cum_4d': 8.30,
            'last_vwap_cum_2d': 8.38,
            'last_vwap_cum_3d': 8.32,
            'percent': 3.5,
            'high': 8.60,
            'low': 8.20,
            'open': 8.25
        }]).set_index('code')

        self.gui.current_df = mock_df
        # 切换到 Tab 2
        self.gui._on_tab_changed(1)
        self.assertIn("300058", self.gui.lbl_300058_title.text())
        self.assertIn("蓝色光标", self.gui.lbl_300058_title.text())
        self.assertGreater(self.gui.tbl_300058_cols.rowCount(), 5)
        self.assertIn("评估报告", self.gui.txt_cond1_eval.toHtml())

    def test_tab2_compact_layout_and_dynamic_stock_query(self):
        import pandas as pd
        mock_df = pd.DataFrame([
            {
                'code': '300058',
                'name': '蓝色光标',
                'close': 8.50,
                'nclose': 8.45,
                'vwap_cum_2d': 8.40,
                'vwap_cum_3d': 8.35,
            },
            {
                'code': '600519',
                'name': '贵州茅台',
                'close': 1680.0,
                'nclose': 1685.0,
                'vwap_cum_2d': 1670.0,
                'vwap_cum_3d': 1660.0,
            }
        ]).set_index('code')

        self.gui.current_df = mock_df

        # 1. 验证 Tab 2 顶部工具条控件存在且处于单行
        self.assertTrue(hasattr(self.gui, 'txt_diag_code'))
        self.assertTrue(hasattr(self.gui, 'btn_diag_query'))
        self.assertTrue(hasattr(self.gui, 'btn_diag_quick_300058'))

        # 2. 查询 600519
        self.gui.txt_diag_code.setText("600519")
        self.gui._on_diag_query_triggered()
        self.assertIn("600519", self.gui.lbl_300058_title.text())
        self.assertIn("贵州茅台", self.gui.lbl_300058_title.text())
        self.assertEqual(self.gui.tabs.tabText(1), "🎯 600519 精细诊断")

        # 3. 快速切回 300058
        self.gui._quick_diagnose_code("300058")
        self.assertIn("300058", self.gui.lbl_300058_title.text())
        self.assertIn("蓝色光标", self.gui.lbl_300058_title.text())
        self.assertEqual(self.gui.txt_diag_code.text(), "300058")

    def test_query_engine_execution(self):
        import pandas as pd
        mock_df = pd.DataFrame([
            {
                'code': '300058',
                'name': '蓝色光标',
                'close': 8.50,
                'nclose': 8.45,
                'vwap_cum_2d': 8.40,
                'percent': 3.5,
            },
            {
                'code': '600519',
                'name': '贵州茅台',
                'close': 1680.0,
                'nclose': 1685.0,
                'vwap_cum_2d': 1670.0,
                'percent': -1.2,
            }
        ]).set_index('code')

        self.gui.current_df = mock_df

        # 测试 Query 表达式: percent > 0
        self.gui.txt_query.setText("percent > 0")
        self.gui._apply_combined_filter()
        self.assertIn("Query 命中: 1", self.gui.lbl_status.text())
        self.assertEqual(self.gui.tbl_all.rowCount(), 1)

        # 测试复杂公式: nclose >= 1.005 * vwap_cum_2d
        self.gui.txt_query.setText("nclose >= 1.005 * vwap_cum_2d")
        self.gui._apply_combined_filter()
        self.assertNotIn("❌", self.gui.lbl_status.text())

    def test_port_conflict_adaptation_and_close_event(self):
        import socket
        from ats.ui.ipc_tester_gui import find_available_ipc_port, IPCTesterGUI

        # 占用一个临时端口
        temp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        temp_sock.bind(('127.0.0.1', 26690))
        temp_sock.listen(1)

        try:
            # 探测可用端口应自动避开 26690
            avail = find_available_ipc_port(start_port=26690)
            self.assertNotEqual(avail, 26690)
            self.assertGreaterEqual(avail, 26691)

            # 测试实例化与 closeEvent 安全释放
            tester = IPCTesterGUI(default_port=26690)
            self.assertNotEqual(tester.current_port, 26690)
            tester.close()
            self.assertIsNone(tester.ipc_mgr)
        finally:
            temp_sock.close()

    def test_ats_main_window_ipc_tester_integration(self):
        from ats.ui.main_window import ATSMainWindow
        # 验证 ATSMainWindow 拥有 open_ipc_tester_dialog 方法
        self.assertTrue(hasattr(ATSMainWindow, 'open_ipc_tester_dialog'))
        self.assertTrue(callable(getattr(ATSMainWindow, 'open_ipc_tester_dialog')))

    def tearDown(self):
        if hasattr(self.gui, 'ipc_mgr') and self.gui.ipc_mgr:
            self.gui.ipc_mgr.stop()
        self.gui.close()

if __name__ == '__main__':
    unittest.main()
