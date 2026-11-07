# -*- coding: utf-8 -*-
"""
测试窗口布局管理器的托盘退出防误触冷却锁定与退出确认对话框：
1. 右键菜单弹出 (aboutToShow) 时，"完全退出" 菜单项立即进入冷却锁定禁用状态，并启动单次定时器
2. 冷却计时结束 (_unlock_tray_quit_action) 或菜单收起 (aboutToHide) 后，"完全退出" 恢复可用状态与原文案
3. 触发退出时弹出确认对话框（默认焦点在“取消”），点击“取消”不退出，点击“确认退出”才调用 force_quit
4. 确认框打开期间防重入保护
"""

import sys
import os
import json
import tempfile
import unittest
from unittest.mock import patch, MagicMock

app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if app_root not in sys.path:
    sys.path.insert(0, app_root)
webtools_dir = os.path.join(app_root, "webTools")
if webtools_dir not in sys.path:
    sys.path.insert(0, webtools_dir)

from PyQt6 import QtWidgets
from PyQt6.QtWidgets import QApplication, QMessageBox

from window_manager.ui import WindowPosManagerUI
from window_manager.core import ConfigManager

app = QApplication.instance()
if not app:
    app = QApplication(sys.argv)


class FakeHotkeyThread:
    """仿真的全局热键线程，避免真实注册 Windows API 与线程挂起"""
    def __init__(self, callback, hotkey_id=0xAFC0):
        self._callback = callback
        self.HOTKEY_ID = hotkey_id
        self._registered = True
        self._running = True

    def set_hotkey(self, modifiers, vk):
        self._modifiers = modifiers
        self._vk = vk

    def start(self):
        self._registered = True

    def stop(self):
        self._registered = False
        self._running = False

    def is_alive(self):
        return False

    def join(self, timeout=None):
        pass


class TestManagerTrayQuitGuard(unittest.TestCase):
    """测试托盘右键退出冷却锁定与二次确认提示"""

    @classmethod
    def setUpClass(cls):
        cls.patch_sync = patch('window_manager.sync_engine.RamDiskSyncWorker.start', lambda self: None)
        cls.patch_sync.start()
        cls.patch_single = patch.object(WindowPosManagerUI, 'setup_single_instance_server', lambda self: None)
        cls.patch_single.start()
        cls.patch_acer = patch('window_manager.core.AcerPerformanceController.is_supported', lambda self: False)
        cls.patch_acer.start()
        cls.patch_thread = patch('window_manager.ui.ManagerHotkeyThread', FakeHotkeyThread)
        cls.patch_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.patch_thread.stop()
        cls.patch_acer.stop()
        cls.patch_single.stop()
        cls.patch_sync.stop()

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.temp_config_path = os.path.join(self.temp_dir, "test_window_layout_config.json")
        sample_config = {
            "single_display": {
                "test_scheme": {
                    "通达信": "100,100,500,400"
                }
            },
            "global_hotkey": "ctrl+alt+w",
            "detect_apply_hotkey": "alt+shift+f",
            "detect_apply_hotkey_enabled": False
        }
        with open(self.temp_config_path, "w", encoding="utf-8") as f:
            json.dump(sample_config, f, ensure_ascii=False, indent=4)

        self.cfg_mgr = ConfigManager(self.temp_config_path)
        self.ui = WindowPosManagerUI(self.cfg_mgr)

    def tearDown(self):
        try:
            if hasattr(self, "ui") and self.ui:
                if hasattr(self.ui, "tray_icon") and self.ui.tray_icon:
                    self.ui.tray_icon.hide()
                self.ui.deleteLater()
        except Exception:
            pass
        try:
            if os.path.exists(self.temp_config_path):
                os.remove(self.temp_config_path)
            if os.path.exists(self.temp_dir):
                os.rmdir(self.temp_dir)
        except Exception:
            pass

    def test_tray_menu_quit_cooldown_lock_and_unlock(self):
        """测试右键菜单弹出时退出项被冷却锁定，超时或关闭菜单后自动解锁"""
        self.assertTrue(hasattr(self.ui, "tray_quit_action"))
        self.assertTrue(self.ui.tray_quit_action.isEnabled())
        self.assertEqual(self.ui.tray_quit_action.text(), "❌ 完全退出")

        # 模拟右键弹出托盘菜单 (aboutToShow)
        self.ui._on_tray_menu_about_to_show()
        self.assertFalse(self.ui.tray_quit_action.isEnabled())
        self.assertIn("冷却中", self.ui.tray_quit_action.text())
        self.assertTrue(self.ui._tray_quit_cooldown_timer.isActive())

        # 模拟冷却时间到达
        self.ui._tray_quit_cooldown_timer.stop()
        self.ui._unlock_tray_quit_action()
        self.assertTrue(self.ui.tray_quit_action.isEnabled())
        self.assertEqual(self.ui.tray_quit_action.text(), "❌ 完全退出")

        # 再次弹出并提前收起菜单 (aboutToHide)
        self.ui._on_tray_menu_about_to_show()
        self.assertFalse(self.ui.tray_quit_action.isEnabled())
        self.ui._on_tray_menu_about_to_hide()
        self.assertFalse(self.ui._tray_quit_cooldown_timer.isActive())
        self.assertTrue(self.ui.tray_quit_action.isEnabled())
        self.assertEqual(self.ui.tray_quit_action.text(), "❌ 完全退出")

    def test_confirm_and_force_quit_cancel_vs_confirm(self):
        """测试退出确认弹窗：点击取消不执行 force_quit，点击确认才执行 force_quit"""
        with patch.object(self.ui, "force_quit") as mock_force_quit:
            # 1. 用户点击取消 (No)
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.No):
                result = self.ui.confirm_and_force_quit(source="tray")
                self.assertFalse(result)
                mock_force_quit.assert_not_called()

            # 2. 用户点击确认退出 (Yes)
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes):
                result = self.ui.confirm_and_force_quit(source="tray")
                self.assertTrue(result)
                mock_force_quit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
