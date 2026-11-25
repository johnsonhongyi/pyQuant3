# -*- coding: utf-8 -*-
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from ats.intraday_strategy_engine import IntradayStrategyEngine


class TestIntradayLadderDynamicPricing(unittest.TestCase):
    def setUp(self):
        self.engine = IntradayStrategyEngine.get_instance()
        self.engine.reset_state("688845")
        self.engine.reset_state("600519")
        self.engine.reset_state("300750")

    def tearDown(self):
        self.engine.reset_state("688845")
        self.engine.reset_state("600519")
        self.engine.reset_state("300750")

    def test_new_stock_timeline_nodes_and_scenarios_adapt_to_issue_price(self):
        spec_mock = {
            "code": "688845",
            "name": "傲拓科技",
            "issue_price": 18.18,
            "float_shares_wan": 2000.0,
            "float_mv_yi": 3.64,
            "sector_tags": ["工业软件", "科创板"],
        }
        with patch.object(self.engine, "is_stock_first_listing_day", return_value=True), \
             patch.object(self.engine, "is_stock_unlisted", return_value=False), \
             patch.object(self.engine, "get_stock_ladder_spec", return_value=spec_mock), \
             patch.object(self.engine, "auto_select_strategy", return_value={}):
            nodes = self.engine.get_timeline_nodes_def("688845")
            self.assertEqual(len(nodes), 7)
            node1_text = nodes[0]["strong_signals"] + nodes[0]["action_guide"]
            self.assertIn("54.54元", node1_text)
            self.assertIn("36.36元", node1_text)
            self.assertNotIn("560.64", node1_text)
            self.assertNotIn("373元", node1_text)
            self.assertNotIn("激光", nodes[4]["strong_signals"])
            self.assertIn("工业软件", nodes[4]["strong_signals"])

            scenarios = self.engine.get_scenario_specs("688845")
            self.assertEqual(len(scenarios), 4)
            all_labels = "\n".join(s["label"] for s in scenarios)
            self.assertNotIn("815元", all_labels)
            self.assertNotIn("540元", all_labels)
            self.assertNotIn("355元", all_labels)
            self.assertNotIn("310元", all_labels)
            self.assertIn("56.36元", all_labels)  # 18.18 * 3.10
            self.assertIn("79.26元", all_labels)  # 18.18 * 4.36

            df_a = self.engine.generate_scenario_intraday_df("A_SUPER_TREND", code="688845")
            self.assertEqual(len(df_a), 253)
            self.assertAlmostEqual(float(df_a.iloc[0]["open"]), 56.36, places=2)
            self.assertAlmostEqual(float(df_a.iloc[-1]["close"]), 79.26, places=2)

    def test_regular_stock_scenarios_respect_board_limit(self):
        with patch.object(self.engine, "is_stock_first_listing_day", return_value=False), \
             patch.object(self.engine, "is_stock_unlisted", return_value=False), \
             patch.object(self.engine, "_resolve_stock_ref_price", return_value=(100.0, False)):
            # 主板 10%
            df_main = self.engine.generate_scenario_intraday_df("A_SUPER_TREND", code="600519")
            self.assertTrue((df_main["high"] <= 110.0).all())
            self.assertTrue((df_main["low"] >= 90.0).all())
            self.assertAlmostEqual(float(df_main.iloc[-1]["close"]), 110.0, places=2)

            # 创业板 20%
            df_cyb = self.engine.generate_scenario_intraday_df("A_SUPER_TREND", code="300750")
            self.assertTrue((df_cyb["high"] <= 120.0).all())
            self.assertTrue((df_cyb["low"] >= 80.0).all())
            self.assertAlmostEqual(float(df_cyb.iloc[-1]["close"]), 120.0, places=2)

    def test_evaluate_seven_nodes_recovers_from_stale_low_lock(self):
        spec_mock = {
            "code": "688845",
            "name": "傲拓科技",
            "issue_price": 18.18,
            "float_shares_wan": 2000.0,
            "float_mv_yi": 3.64,
        }
        with patch.object(self.engine, "is_stock_first_listing_day", return_value=False), \
             patch.object(self.engine, "is_stock_unlisted", return_value=False), \
             patch.object(self.engine, "get_stock_ladder_spec", return_value=spec_mock):
            # 模拟历史遗留脏锁值 1.10
            st = self.engine._get_stock_state("688845", 18.18)
            st["node_locked_params"]["node_2"] = 1.10
            st["node_locked_params"]["node_2_first_attack"] = 1.10

            res = self.engine.evaluate_seven_nodes(
                code="688845",
                current_time_str="23:30:00",
                open_price=18.18,
                price=18.18,
                high_price=18.18,
                low_price=18.18,
                vwap=18.18,
                turnover_rate=0.0,
                amount=0.0,
                last_close=18.18,
            )
            node2_obs = res["node_results"][1]["observed_val"]
            self.assertIn("18.18元", node2_obs)
            self.assertNotIn("1.10元", node2_obs)


if __name__ == "__main__":
    unittest.main()
