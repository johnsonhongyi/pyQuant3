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


if __name__ == '__main__':
    unittest.main()
