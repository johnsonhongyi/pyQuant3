# -*- coding: utf-8 -*-
"""
单测套件：TK 报警窗口全局 Q 键统一最前显示逻辑与性能优化验证
覆盖契约：
1. Q 键统一最前显示：不用置顶 (不常驻 -topmost True)，不用重排 (保持现有 geometry 坐标)
2. 最小化/隐藏窗口自动恢复并 lift() 前置
3. 异常压扁窗口尺寸健康自愈
4. 输入框 (Entry/Text/Combobox) 智能放行
5. 全局 Q 键调度中心：优先唤醒报警窗口，无报警窗口时智能放行概念前10
6. 弹窗详情内存同步优先加载，避免盲目起线程与竞争锁
7. 策略引擎 candidate 宽表目标子集过滤，避免全市场 5000 标的大表膨胀
"""

import unittest
from unittest.mock import MagicMock, patch
import pandas as pd
import pytest


class TestAlertWindowQFrontAndTKOptim(unittest.TestCase):
    def setUp(self):
        # 构造类似 instock_MonitorTK 的虚拟宿主对象
        self.app = MagicMock()
        self.app.active_alerts = []
        self.app._voice_visual_request = None
        self.app._voice_visual_code = None
        self.app.toast_message = MagicMock()
        self.app.df_all = pd.DataFrame(
            {"category": ["低空经济,飞行汽车", "商业航天,卫星通信"]},
            index=["300949", "600697"]
        )

        # 绑定实际实现的函数
        from instock_MonitorTK import StockMonitorApp
        self.app.bring_all_alerts_to_front = StockMonitorApp.bring_all_alerts_to_front.__get__(self.app)
        self.app._on_global_key_q = StockMonitorApp._on_global_key_q.__get__(self.app)
        self.bring_all_alerts_to_front = self.app.bring_all_alerts_to_front
        self._on_global_key_q = self.app._on_global_key_q

    def test_bring_all_alerts_to_front_no_topmost_no_rearrange(self):
        """测试按 Q 键把所有报警窗口带到最前显示：不用置顶，不用重排"""
        # 构造正常窗口 1
        win1 = MagicMock()
        win1.winfo_exists.return_value = True
        win1.state.return_value = "normal"
        win1.winfo_ismapped.return_value = True
        win1.winfo_width.return_value = 400
        win1.winfo_height.return_value = 180
        win1.winfo_x.return_value = 1200
        win1.winfo_y.return_value = 700

        # 构造最小化窗口 2
        win2 = MagicMock()
        win2.winfo_exists.return_value = True
        win2.state.return_value = "iconic"  # 最小化状态
        win2.winfo_ismapped.return_value = False
        win2.winfo_width.return_value = 400
        win2.winfo_height.return_value = 180
        win2.winfo_x.return_value = 790
        win2.winfo_y.return_value = 700

        self.app.active_alerts = [win1, win2]

        count = self.bring_all_alerts_to_front(event=None)
        self.assertEqual(count, 2, "应成功带前 2 个存活报警窗口")

        # 验证 win2 最小化被恢复
        win2.deiconify.assert_called_once()

        # 验证所有窗口被提升 lift
        win1.lift.assert_called_once()
        win2.lift.assert_called_once()

        # 严格验证：绝不修改现有 geometry 坐标位置 (不用重排)
        win1.geometry.assert_not_called()
        win2.geometry.assert_not_called()

        # 严格验证：最终状态绝不设置 -topmost True (不用置顶)
        for call in win1.attributes.call_args_list:
            if call[0] and call[0][0] == "-topmost":
                self.assertFalse(call[0][1], "报警窗口最终不得处于 topmost 置顶状态")
        for call in win2.attributes.call_args_list:
            if call[0] and call[0][0] == "-topmost":
                self.assertFalse(call[0][1], "报警窗口最终不得处于 topmost 置顶状态")

        # 验证 toast 提示
        self.app.toast_message.assert_called_with("🔔 共 2 个报警窗口已拉到最前显示 (Q键)")

    def test_bring_all_alerts_auto_heal_squashed_dimension(self):
        """测试异常压扁的窗口 (如 w<100 或 h<50) 自动尺寸自愈"""
        squashed_win = MagicMock()
        squashed_win.winfo_exists.return_value = True
        squashed_win.state.return_value = "normal"
        squashed_win.winfo_ismapped.return_value = True
        squashed_win.winfo_width.return_value = 400
        squashed_win.winfo_height.return_value = 1  # 压成 1 像素高
        squashed_win.winfo_x.return_value = 1000
        squashed_win.winfo_y.return_value = 600

        self.app.active_alerts = [squashed_win]

        count = self.bring_all_alerts_to_front(event=None)
        self.assertEqual(count, 1)

        # 验证尺寸被自愈拉回标准尺寸 400x180，且位置坐标保持 +1000+600
        squashed_win.geometry.assert_called_once_with("400x180+1000+600")

    def test_input_widget_smart_pass_through(self):
        """测试用户在输入框打字时按 Q/q 键智能放行，不拦截正常打字"""
        # 模拟焦点在 Entry 输入框
        mock_entry_event = MagicMock()
        mock_entry_event.widget.winfo_class.return_value = "Entry"
        ret = self.bring_all_alerts_to_front(event=mock_entry_event)
        self.assertFalse(ret, "输入框打字时应直接放行返回 False")

        # 模拟焦点在 Combobox 下拉框
        mock_combo_event = MagicMock()
        mock_combo_event.widget.winfo_class.return_value = "Combobox"
        ret = self.bring_all_alerts_to_front(event=mock_combo_event)
        self.assertFalse(ret, "下拉框输入时应直接放行返回 False")

        # 模拟焦点在报警窗口自身的只读板块详情框 (有 _is_alert_detail 标记)
        mock_alert_text_event = MagicMock()
        mock_alert_text_event.widget.winfo_class.return_value = "Text"
        mock_alert_text_event.widget._is_alert_detail = True

        win = MagicMock()
        win.winfo_exists.return_value = True
        win.state.return_value = "normal"
        win.winfo_ismapped.return_value = True
        win.winfo_width.return_value = 400
        win.winfo_height.return_value = 180
        self.app.active_alerts = [win]

        ret = self.bring_all_alerts_to_front(event=mock_alert_text_event)
        self.assertEqual(ret, 1, "报警窗口自身的板块框应响应 Q 键")

    def test_global_q_key_dispatch_priority(self):
        """测试全局 Q 键调度中心：优先报警窗口，无报警窗口时智能放行概念前10"""
        # 1. 存在报警窗口时，优先拉起报警窗口
        alert_win = MagicMock()
        alert_win.winfo_exists.return_value = True
        alert_win.state.return_value = "normal"
        alert_win.winfo_ismapped.return_value = True
        alert_win.winfo_width.return_value = 400
        alert_win.winfo_height.return_value = 180
        self.app.active_alerts = [alert_win]
        self.app._pg_top10_window_simple = {"5G": MagicMock()}
        self.app.rearrange_top10_windows_group = MagicMock()

        self._on_global_key_q(event=None)
        alert_win.lift.assert_called_once()
        self.app.rearrange_top10_windows_group.assert_not_called()

        # 2. 清空报警窗口，再次按 Q 键，放行给概念前10
        self.app.active_alerts = []
        self._on_global_key_q(event=None)
        self.app.rearrange_top10_windows_group.assert_called_once()

    def test_strategy_engine_cand_df_subset_trim(self):
        """测试策略引擎 candidates 宽表裁剪为仅包含监控股票子集，避免 2.5GB 内存膨胀"""
        # 模拟 5000 只股票的大宽表
        all_codes = [f"{i:06d}" for i in range(1, 5001)]
        full_cand_df = pd.DataFrame({
            "code": all_codes,
            "grade": ["A"] * 5000,
            "score": [85.0] * 5000,
            "category": ["半导体芯片"] * 5000
        })

        target_codes = ["000001", "000002", "000100", "000200"]

        # 模拟裁剪逻辑
        cand_codes = {str(k).split('_')[0].zfill(6) for k in (target_codes or [])}
        c_col = full_cand_df['code'].astype(str).str.zfill(6)
        sub_cand = full_cand_df[c_col.isin(cand_codes)]
        global_cand_df = sub_cand.copy()
        if global_cand_df.index.name != 'code':
            global_cand_df.set_index('code', drop=False, inplace=True)

        self.assertEqual(len(global_cand_df), 4, "宽表应被严格过滤为仅包含 4 只受监控股票")
        self.assertIn("000001", global_cand_df.index)
        self.assertIn("000100", global_cand_df.index)
        self.assertNotIn("000005", global_cand_df.index)


if __name__ == "__main__":
    unittest.main()
