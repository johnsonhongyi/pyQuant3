# -*- coding: utf-8 -*-
import os
import sys
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication


class TestSBCZoom2xAndNuitkaFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_sbc_x_key_zoom_2x_and_restore_preserves_normal_geometry(self):
        from ats.ui.intraday_strategy_dialog import SBCIntradayChartDialog

        with patch.object(SBCIntradayChartDialog, "reload_chart", return_value=None):
            dlg = SBCIntradayChartDialog(code="999999")
            dlg.async_load_enabled = False
        try:
            dlg.resize(500, 360)
            dlg.move(100, 100)
            orig_geo = QRect(dlg.geometry())
            dlg._unmaximized_size = (orig_geo.width(), orig_geo.height())

            # 首次按 X：放大两倍（在屏幕可用范围内）
            ev1 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_X, Qt.KeyboardModifier.NoModifier)
            dlg.keyPressEvent(ev1)
            self.assertIsNotNone(dlg._zoom2x_restore_geometry)
            zoomed_geo = dlg.geometry()
            self.assertGreater(zoomed_geo.width(), orig_geo.width())
            self.assertGreater(zoomed_geo.height(), orig_geo.height())
            self.assertEqual(dlg.btn_zoom_2x.text(), "🔍 1x还原")

            # 临时放大态下 _save_sbc_geometry 不得污染正常尺寸
            dlg._save_sbc_geometry()
            self.assertEqual(dlg._unmaximized_size, (orig_geo.width(), orig_geo.height()))

            # 再次按 X：还原到原有位置和大小
            ev2 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_X, Qt.KeyboardModifier.NoModifier)
            dlg.keyPressEvent(ev2)
            self.assertIsNone(dlg._zoom2x_restore_geometry)
            self.assertEqual(dlg.geometry(), orig_geo)
            self.assertEqual(dlg.btn_zoom_2x.text(), "🔍 2x")
        finally:
            dlg.close()

    def test_tdx_is_trading_day_uses_date_cache(self):
        from ats.tdx_realtime_fetcher import TDXGlobalCachePool, cct

        TDXGlobalCachePool._TRADING_DAY_CACHE.clear()
        with patch.object(cct, "get_day_istrade_date", return_value=True) as mock_fn:
            self.assertTrue(TDXGlobalCachePool.is_trading_day("2026-11-17"))
            self.assertTrue(TDXGlobalCachePool.is_trading_day("2026-11-17"))
            self.assertEqual(mock_fn.call_count, 1)

    def test_sys_utils_get_base_path_nuitka_ignores_outer_exe_dir(self):
        import sys_utils

        fake_outer_dir = os.path.abspath(os.path.join("build"))
        fake_outer_bin = os.path.join(fake_outer_dir, "ATS_Terminal_Nuitka.exe")
        with patch.dict(
            os.environ,
            {
                "NUITKA_ONEFILE_DIRECTORY": fake_outer_dir,
                "NUITKA_ONEFILE_BINARY": fake_outer_bin,
            },
            clear=False,
        ):
            with patch.object(sys, "nuitka_version", (4, 1, 1), create=True):
                with patch("sys_utils.get_app_root", return_value=r"D:\FakeAppRoot"):
                    resolved = sys_utils.get_base_path()
                    expected = os.path.dirname(os.path.abspath(sys_utils.__file__))
                    self.assertEqual(os.path.normpath(resolved), os.path.normpath(expected))

    def test_kline_cache_ttl_long_periods(self):
        from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

        fetcher = TDXRealtimeFetcher.__new__(TDXRealtimeFetcher)
        self.assertEqual(fetcher._get_kline_cache_ttl("day"), 180.0)
        self.assertEqual(fetcher._get_kline_cache_ttl("week"), 180.0)
        self.assertEqual(fetcher._get_kline_cache_ttl("month"), 180.0)
        self.assertEqual(fetcher._get_kline_cache_ttl("2d"), 60.0)
        self.assertEqual(fetcher._get_kline_cache_ttl("3d"), 60.0)
        self.assertEqual(fetcher._get_kline_cache_ttl("60m"), 60.0)
        self.assertEqual(fetcher._get_kline_cache_ttl("15m"), 30.0)
        self.assertEqual(fetcher._get_kline_cache_ttl("5m"), 5.0)

    def test_capital_dragon_index_fetch_does_not_block_when_conn_lock_busy(self):
        import threading
        import time
        from ats.capital_dragon_engine import CapitalDragonEngine
        from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

        cde = CapitalDragonEngine()
        cde._index_data_cache = {"999999": {"amount_yi": 5000.0, "price": 3600.0}}
        cde._index_cache_ts = 0.0

        fake_fetcher = type("FakeFetcher", (), {})()
        fake_fetcher._conn_lock = threading.Lock()
        fake_fetcher._is_connected = True
        fake_fetcher.api = object()

        fake_fetcher._conn_lock.acquire()
        try:
            with patch.object(TDXRealtimeFetcher, "get_instance", return_value=fake_fetcher):
                t0 = time.monotonic()
                res = cde._fetch_tdx_index_data(["999999"])
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.2)
                self.assertIn("999999", res)
        finally:
            fake_fetcher._conn_lock.release()

    def test_batch_snapshot_pool_shared_by_single_fetch_and_suppresses_single_log(self):
        from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

        fetcher = TDXRealtimeFetcher.__new__(TDXRealtimeFetcher)
        fetcher.add_log = lambda *a, **kw: None
        fetcher.get_circulation_shares = lambda _c: 1e8
        batch_quotes = [
            {"code": "600519", "price": 1500.0, "last_close": 1480.0, "open": 1485.0, "high": 1510.0, "low": 1480.0, "vol": 1000, "amount": 1.5e8},
            {"code": "300750", "price": 200.0, "last_close": 195.0, "open": 196.0, "high": 202.0, "low": 195.0, "vol": 2000, "amount": 4.0e7},
        ]
        with patch.object(fetcher, "get_security_quotes_safe", return_value=batch_quotes) as mock_quotes:
            with patch.object(fetcher, "_record_auction_snapshot", side_effect=lambda s: s):
                batch_res = fetcher.fetch_batch_stock_snapshots(["600519", "300750"])
                self.assertEqual(set(batch_res.keys()), {"600519", "300750"})
                self.assertEqual(mock_quotes.call_count, 1)

                # 单只查询应直接命中 2 秒共享池缓存，0 次额外网络请求
                s1 = fetcher.fetch_stock_snapshot("600519")
                s2 = fetcher.fetch_stock_snapshot("300750")
                self.assertEqual(s1.get("price"), 1500.0)
                self.assertEqual(s2.get("price"), 200.0)
                self.assertEqual(mock_quotes.call_count, 1)

    def test_fetch_kline_bars_and_get_yesterday_ohlc_no_recursion(self):
        import pandas as pd
        from ats.tdx_realtime_fetcher import TDXRealtimeFetcher, TDXGlobalCachePool

        fetcher = TDXRealtimeFetcher.__new__(TDXRealtimeFetcher)
        fetcher.add_log = lambda *a, **kw: None
        fetcher.get_circulation_shares = lambda _c: 1e8
        fetcher._kline_bars_cache = {}
        fetcher._tdd_raw_daily_cache = {}
        fetcher._yesterday_ohlc_cache = {}

        sample_daily = pd.DataFrame({
            "date": ["2026-11-16"],
            "open": [10.0],
            "high": [10.5],
            "low": [9.8],
            "close": [10.2],
            "vol": [1000.0],
            "amount": [1e6],
        }).set_index("date")

        def fake_get_quotes(codes):
            # 模拟 fetch_stock_snapshot 内部触发 get_yesterday_ohlc 的真实调用链
            ohlc = fetcher.get_yesterday_ohlc(codes[0])
            return [{
                "code": codes[0],
                "price": 10.6,
                "open": 10.3,
                "high": 10.8,
                "low": 10.2,
                "last_close": ohlc.get("close", 10.2),
                "vol": 1500.0,
                "amount": 1.6e6,
            }]

        with patch("JSONData.tdx_data_Day.get_tdx_Exp_day_to_df", return_value=sample_daily):
            with patch.object(TDXGlobalCachePool, "is_trading_day", return_value=True):
                with patch.object(fetcher, "get_security_quotes_safe", side_effect=fake_get_quotes):
                    with patch.object(fetcher, "_record_auction_snapshot", side_effect=lambda s: s):
                        df_res = fetcher.fetch_kline_bars("600619", category="day", count=5, source="tdd")
                        self.assertFalse(df_res.empty)
                        ohlc = fetcher.get_yesterday_ohlc("600619")
                        self.assertEqual(ohlc.get("close"), 10.2)


if __name__ == "__main__":
    unittest.main()
