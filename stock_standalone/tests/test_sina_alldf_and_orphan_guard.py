# -*- coding: utf-8 -*-
import os
import sys
import unittest
import pandas as pd

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from sys_utils import is_process_alive
from JSONData import tdx_data_Day as tdd


class TestSinaAlldfAndOrphanGuard(unittest.TestCase):
    def test_is_process_alive(self):
        current_pid = os.getpid()
        self.assertTrue(is_process_alive(current_pid), "Current running process should be alive")
        self.assertFalse(is_process_alive(99999999), "Non-existent PID should not be alive")
        self.assertFalse(is_process_alive(None), "None PID should return False")
        self.assertFalse(is_process_alive(-1), "Negative PID should return False")

    def test_get_sina_alldf_network_empty_robustness(self):
        """测试当新浪网络请求 3 次全部失败返回空 df 时，不会抛出 KeyError: 'close' 异常"""
        import JSONData.sina_data as sina_data
        orig_get_stock_list_data = sina_data.Sina.get_stock_list_data
        try:
            # 模拟新浪接口返回空 DataFrame (带 __error__)
            empty_df = pd.DataFrame()
            empty_df.attrs['__error__'] = {"code": "SINA_NETWORK_TIMEOUT", "exc_msg": "Timeout"}
            sina_data.Sina.get_stock_list_data = lambda self, *args, **kwargs: empty_df

            res = tdd.getSinaAlldf(market=['600000', '000001'])
            self.assertIsInstance(res, pd.DataFrame)
            # 验证返回了合法的 DataFrame 或带 __error__ 属性，而非抛出 KeyError: 'close'
            if res.empty:
                self.assertIn('__error__', res.attrs)
        finally:
            sina_data.Sina.get_stock_list_data = orig_get_stock_list_data

    def test_get_sina_alldf_fallback_to_cached_market_json(self):
        """测试当市场级全量拉取遇到网络空数据时，正确回退到 rl.get_sina_Market_json"""
        import JSONData.sina_data as sina_data
        import JSONData.realdatajson as rl
        
        orig_get_stock_list_data = sina_data.Sina.get_stock_list_data
        orig_get_sina_Market_json = rl.get_sina_Market_json
        
        mock_baseline = pd.DataFrame({
            'code': ['600000', '000001'],
            'name': ['浦发银行', '平安银行'],
            'close': [10.5, 12.0],
            'llastp': [10.0, 11.8],
            'now': [10.5, 12.0],
            'b1': [10.4, 11.9],
            'volume': [10000, 20000],
            'b1_v': [100, 200],
            'b2_v': [50, 60],
        }).set_index('code')

        try:
            sina_data.Sina.get_stock_list_data = lambda self, *args, **kwargs: pd.DataFrame()
            rl.get_sina_Market_json = lambda market='all', *args, **kwargs: mock_baseline.copy()
            
            res = tdd.getSinaAlldf(market='all')
            self.assertIsInstance(res, pd.DataFrame)
            self.assertFalse(res.empty)
            self.assertIn('percent', res.columns)
            self.assertIn('trade', res.columns)
            self.assertIn('600000', res.index)
        finally:
            sina_data.Sina.get_stock_list_data = orig_get_stock_list_data
            rl.get_sina_Market_json = orig_get_sina_Market_json

    def test_get_sina_alldf_nan_percent_invariant(self):
        """测试数据安全不变量：当 llastp 缺失或非正时，percent 保留 NaN 而非静默填充 0.0"""
        import numpy as np
        import JSONData.sina_data as sina_data
        import JSONData.realdatajson as rl

        orig_get_stock_list_data = sina_data.Sina.get_stock_list_data
        orig_get_sina_Market_json = rl.get_sina_Market_json
        orig_get_market_price = rl.get_market_price_sina_dd_realTime

        mock_raw = pd.DataFrame({
            'code': ['600000', '000001'],
            'name': ['浦发银行', '平安银行'],
            'open': [10.5, 12.0],
            'close': [10.5, 12.0],
            'llastp': [0.0, -1.0],  # 无效或缺失前收盘价
            'now': [10.5, 12.0],
            'volume': [1000, 2000],
        }).set_index('code')

        try:
            sina_data.Sina.get_stock_list_data = lambda self, *args, **kwargs: mock_raw.copy()
            rl.get_sina_Market_json = lambda market='all', *args, **kwargs: pd.DataFrame()
            rl.get_market_price_sina_dd_realTime = lambda dm, *args, **kwargs: dm
            res = tdd.getSinaAlldf(market=['600000', '000001'])
            self.assertIsInstance(res, pd.DataFrame)
            self.assertIn('percent', res.columns)
            # percent 必须为 NaN，不能被静默伪装成 0.0
            self.assertTrue(np.isnan(res.loc['600000', 'percent']))
            self.assertTrue(np.isnan(res.loc['000001', 'percent']))
        finally:
            sina_data.Sina.get_stock_list_data = orig_get_stock_list_data
            rl.get_sina_Market_json = orig_get_sina_Market_json
            rl.get_market_price_sina_dd_realTime = orig_get_market_price

    def test_tdx_init_attempted_today_guard(self):
        """测试盘前 TDX 全量初始化的单日单次守卫及孤儿进程异常恢复"""
        from data_utils import _tdx_init_attempted_today

        class MockGValues:
            def __init__(self):
                self._data = {}
            def getkey(self, k):
                return self._data.get(k)
            def setkey(self, k, v):
                self._data[k] = v

        gv = MockGValues()
        today = "2026-11-11"

        # 1. 跨交易日（未尝试）
        gv.setkey("tdx.init.attempt.date", "2026-11-10")
        self.assertFalse(_tdx_init_attempted_today(gv, today, os.getpid(), is_process_alive))

        # 2. 今日已完成
        gv.setkey("tdx.init.attempt.date", today)
        gv.setkey("tdx.init.status", "done")
        self.assertTrue(_tdx_init_attempted_today(gv, today, os.getpid(), is_process_alive))

        # 3. 今日状态为 running，但 attempt_pid 已死亡 -> 自动降级为 failed，并返回 True 抑制重试
        gv.setkey("tdx.init.status", "running")
        gv.setkey("tdx.init.attempt.pid", 99999999)
        self.assertTrue(_tdx_init_attempted_today(gv, today, os.getpid(), is_process_alive))
        self.assertEqual(gv.getkey("tdx.init.status"), "failed")
        self.assertFalse(gv.getkey("tdx.init.done"))
        self.assertIn("exited before completion", gv.getkey("tdx.init.error"))

        # 4. 今日状态为 running，attempt_pid 为当前存活进程 -> 维持 running，返回 True
        gv.setkey("tdx.init.status", "running")
        gv.setkey("tdx.init.attempt.pid", os.getpid())
        self.assertTrue(_tdx_init_attempted_today(gv, today, os.getpid(), is_process_alive))
        self.assertEqual(gv.getkey("tdx.init.status"), "running")

    def test_emergency_cleanup_non_main_process_guard(self):
        """测试 emergency_cleanup_subprocesses 在非 MainProcess 下安全守卫"""
        import multiprocessing as mp
        from instock_MonitorTK import emergency_cleanup_subprocesses

        current_p = mp.current_process()
        orig_name = current_p.name
        try:
            current_p.name = "SubProcess_Worker_1"
            # 如果没有守卫，会尝试执行子进程回收打印与清理，有了守卫直接安全 return
            emergency_cleanup_subprocesses()
        finally:
            current_p.name = orig_name

    def test_load_stock_codes_suspended_log_throttling(self):
        """测试 Session 过滤停牌股日志节流，每日相同数量只输出一次 INFO，避免高频刷屏"""
        from unittest.mock import patch
        from JSONData import sina_data
        import JohnsonUtil.commonTips as cct

        # 设置测试排除停牌列表
        cct.GlobalValues().setkey('suspended_codes', ['600000', '000001', '000002'])
        cct.GlobalValues().setkey('sina.suspended_log_info', None)

        sina_obj = sina_data.Sina()

        with patch.object(sina_data.log, 'info') as mock_info:
            # 1. 首次过滤，应当输出一条 INFO
            sina_obj.load_stock_codes(['600000', '000001', '000002', '600519'])
            self.assertEqual(mock_info.call_count, 1)
            self.assertIn("Session过滤停牌/无效股: 3 只", mock_info.call_args[0][0])

            # 2. 紧接着多次高频调用，数量和日期均未变，调用次数必须保持为 1（完全零刷屏、零重复格式化）
            for _ in range(10):
                sina_obj.load_stock_codes(['600000', '000001', '000002', '600519'])
            self.assertEqual(mock_info.call_count, 1)

            # 3. 当停牌数量发生变化时（如从 3 变 2），应再次输出 INFO 提示
            sina_obj.load_stock_codes(['600000', '000001', '600519'])
            self.assertEqual(mock_info.call_count, 2)
            self.assertIn("Session过滤停牌/无效股: 2 只", mock_info.call_args[0][0])
