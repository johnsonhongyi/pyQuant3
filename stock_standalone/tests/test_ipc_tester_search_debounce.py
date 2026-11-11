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

    def tearDown(self):
        if hasattr(self.gui, 'ipc_mgr') and self.gui.ipc_mgr:
            self.gui.ipc_mgr.stop()
        self.gui.close()

if __name__ == '__main__':
    unittest.main()
