from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

import instock_strategies as ins

NOW = datetime(2026, 11, 18, 10, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
TODAY = "2026-11-18"


class Calendar:
    TRADING_DAYS = [
        "2026-11-18",
        "2026-11-17",
        "2026-11-16",
        "2026-11-13",
        "2026-11-12",
        "2026-11-11",
    ]

    @classmethod
    def is_trading_day(cls, day, market="CN"):
        return day in cls.TRADING_DAYS

    @classmethod
    def prev_trading_day(cls, day, market="CN"):
        if day in cls.TRADING_DAYS:
            idx = cls.TRADING_DAYS.index(day)
            if idx + 1 < len(cls.TRADING_DAYS):
                return cls.TRADING_DAYS[idx + 1]
        return "2026-11-11"


class InStockStrategiesTests(unittest.TestCase):
    def test_extract_rates_handles_ordered_horizons_and_non_finite(self):
        row = {
            "rate_1": 1.5,
            "rate_2": "-0.8",
            "rate_3": float("nan"),
            "rate_4": None,
            "rate_5": 3.2,
        }
        rates, rate_map = ins.extract_rates(row)
        self.assertEqual(rates, [1.5, -0.8, 3.2])
        self.assertEqual(rate_map, {"rate_1": 1.5, "rate_2": -0.8, "rate_5": 3.2})

    def test_keep_increasing_lurking_classification_and_scoring(self):
        hits = [
            {"key": "keep_increasing", "label": "均线多头", "date": "2026-11-17", "age": 1, "rates": [1.8]},
            {"key": "keep_increasing", "label": "均线多头", "date": "2026-11-16", "age": 2, "rates": [1.2, 2.5]},
        ]
        res = ins.classify_multi_day_signal("600001.SH", "均线样本", hits)
        self.assertIsNotNone(res)
        self.assertEqual(res["route"], "instock_keep_increasing")
        self.assertEqual(res["playbook"], "lurking")
        self.assertEqual(res["pattern"], "均线多头趋势潜伏")
        self.assertGreaterEqual(res["score"], 60.0)
        self.assertEqual(res["hit_count"], 2)

    def test_enter_multi_day_pullback_reclaimed_and_veto(self):
        # 1. 冲高后缩量回踩
        peak_pb = ins.classify_multi_day_signal(
            "000001.SZ",
            "异动回踩",
            [{"key": "enter", "label": "放量上涨", "date": "2026-11-16", "age": 2, "rates": [3.5, 1.2]}],
        )
        self.assertIsNotNone(peak_pb)
        self.assertEqual(peak_pb["route"], "instock_pullback")
        self.assertEqual(peak_pb["playbook"], "pullback")
        self.assertEqual(peak_pb["pattern"], "放量异动冲高后缩量回踩")

        # 2. 次日缩量回踩
        shallow_pb = ins.classify_multi_day_signal(
            "000002.SZ",
            "次日缩量",
            [{"key": "enter", "label": "放量上涨", "date": "2026-11-17", "age": 1, "rates": [-1.4]}],
        )
        self.assertIsNotNone(shallow_pb)
        self.assertEqual(shallow_pb["route"], "instock_pullback")
        self.assertEqual(shallow_pb["pattern"], "放量异动次日缩量回踩")

        # 3. 洗盘翻红（同 age=1 下翻红得分高于单纯浅回踩）
        reclaimed = ins.classify_multi_day_signal(
            "000003.SZ",
            "洗盘翻红",
            [{"key": "enter", "label": "放量上涨", "date": "2026-11-17", "age": 1, "rates": [1.0, -2.1, 0.9]}],
        )
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["route"], "instock_pullback")
        self.assertTrue(reclaimed["reclaimed"])
        self.assertEqual(reclaimed["pattern"], "放量异动洗盘后回踩翻红")
        self.assertGreater(reclaimed["score"], shallow_pb["score"])

        # 4. 破位否决（跌破-7%、连续下挫<-5%、高点回撤>9.5%、过度追高>=16%）
        for bad_rates in ([-7.2], [-2.0, -5.5], [8.0, -2.0], [17.5]):
            vetoed = ins.classify_multi_day_signal(
                "000004.SZ",
                "破位样本",
                [{"key": "enter", "label": "放量上涨", "date": "2026-11-16", "age": 2, "rates": bad_rates}],
            )
            self.assertIsNone(vetoed, f"expected veto for rates={bad_rates}")

        # 5. ST 剔除
        self.assertIsNone(
            ins.classify_multi_day_signal(
                "000005.SZ",
                "*ST样本",
                [{"key": "enter", "label": "放量上涨", "date": "2026-11-17", "age": 1, "rates": [1.0]}],
            )
        )

    def test_parking_apron_backtrace_ma250_and_breakthrough_platform(self):
        parking = ins.classify_multi_day_signal(
            "300001.SZ",
            "停机坪样本",
            [{"key": "parking_apron", "label": "停机坪", "date": "2026-11-17", "age": 1, "rates": [1.2]}],
        )
        self.assertEqual(parking["route"], "instock_lurking")
        self.assertEqual(parking["playbook"], "lurking")
        self.assertEqual(parking["pattern"], "停机坪强势整理潜伏")

        ma250 = ins.classify_multi_day_signal(
            "600010.SH",
            "年线回踩",
            [{"key": "backtrace_ma250", "label": "回踩年线", "date": "2026-11-17", "age": 1, "rates": [-1.2, 0.5]}],
        )
        self.assertEqual(ma250["route"], "instock_pullback")
        self.assertEqual(ma250["playbook"], "pullback")
        self.assertEqual(ma250["pattern"], "回踩年线企稳翻红")

        platform_breakout = ins.classify_multi_day_signal(
            "688001.SH",
            "平台突破",
            [
                {"key": "breakthrough_platform", "label": "突破平台", "date": "2026-11-18", "age": 0, "rates": []},
                {"key": "enter", "label": "放量上涨", "date": "2026-11-18", "age": 0, "rates": []},
            ],
        )
        self.assertEqual(platform_breakout["route"], "instock_breakout")
        self.assertEqual(platform_breakout["playbook"], "breakout")
        self.assertEqual(platform_breakout["pattern"], "放量突破平台共振")

        platform_pullback = ins.classify_multi_day_signal(
            "688002.SH",
            "平台回踩",
            [{"key": "breakthrough_platform", "label": "突破平台", "date": "2026-11-16", "age": 2, "rates": [3.0, 1.1]}],
        )
        self.assertEqual(platform_pullback["route"], "instock_pullback")
        self.assertEqual(platform_pullback["pattern"], "突破平台回踩企稳")

    def test_compute_cohort_stats_prefers_multi_day_when_enough_samples(self):
        raw = {
            "enter": [
                {"rates": [1.0, 2.0, 3.0]},
                {"rates": [-1.0, 1.0, 2.0]},
                {"rates": [0.5, 1.5, -1.0]},
                {"rates": [2.0, 2.5, 4.0]},
            ],
            "keep_increasing": [
                {"rates": [1.5]},
                {"rates": [-0.5]},
            ],
        }
        cohorts = ins.compute_cohort_stats(raw)
        self.assertEqual(cohorts["enter"]["samples"], 4)
        self.assertEqual(cohorts["enter"]["win"], 0.75)
        self.assertAlmostEqual(cohorts["enter"]["avg"], 0.02, places=4)
        self.assertEqual(cohorts["keep_increasing"]["samples"], 2)
        self.assertEqual(cohorts["keep_increasing"]["win"], 0.5)
        self.assertAlmostEqual(cohorts["keep_increasing"]["avg"], 0.005, places=4)

    def test_refresh_and_merge_end_to_end(self):
        data = {
            ("cn_stock_strategy_keep_increasing", "2026-11-18"): [
                {"code": "600100", "name": "多头共振", "date": "2026-11-18"},
                {"code": "600101", "name": "ST风险", "date": "2026-11-18"},
            ],
            ("cn_stock_strategy_enter", "2026-11-17"): [
                {"code": "600100", "name": "多头共振", "date": "2026-11-17", "rate_1": -1.5, "rate_2": 1.2},
                {"code": "000200", "name": "单独回踩", "date": "2026-11-17", "rate_1": -1.0},
                {"code": "000201", "name": "破位剔除", "date": "2026-11-17", "rate_1": -8.0},
            ],
            ("cn_stock_strategy_parking_apron", "2026-11-16"): [
                {"code": "300300", "name": "停机坪龙头", "date": "2026-11-16", "rate_1": 1.5, "rate_2": 2.2},
            ],
        }

        def fetcher(table, day):
            return data.get((table, day), [])

        state = {"settings": {"instock_multi": True}}
        cfg = {
            "execution": {
                "signal": {"route_weights": {"instock_pullback": 8, "instock_keep_increasing": 8, "instock_lurking": 7}},
                "instock_scan": {"enabled": True, "lookback_days": 5, "merge_limit": 2, "min_score": 52},
            }
        }
        scan = ins.refresh(state, NOW, Calendar, cfg, fetcher=fetcher)
        self.assertEqual(scan["trade_date"], TODAY)
        self.assertEqual(scan["qualified"], 3)
        symbols = [r["symbol"] for r in scan["rows"]]
        self.assertIn("600100.SH", symbols)
        self.assertIn("000200.SZ", symbols)
        self.assertIn("300300.SZ", symbols)
        self.assertNotIn("600101.SH", symbols)
        self.assertNotIn("000201.SZ", symbols)

        # Merge enriches existing symbol and respects merge_limit for new ones
        pool = [{"symbol": "600100.SH", "name": "多头共振", "route": "theme_trend", "theme": "未标注", "streak": 0}]
        added = ins.merge(pool, state, cfg)
        self.assertEqual(added, 2)
        self.assertEqual(pool[0]["instock_playbook"], "pullback")
        self.assertTrue(pool[0]["instock_reclaimed"])
        self.assertNotEqual(pool[0]["theme"], "未标注")

        # Disabled via user setting instock_multi=False
        state["settings"]["instock_multi"] = False
        self.assertEqual(ins.merge([], state, cfg), 0)


if __name__ == "__main__":
    unittest.main()
