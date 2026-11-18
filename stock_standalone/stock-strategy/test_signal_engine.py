from datetime import datetime, timedelta
import unittest

import signal_engine
from zoneinfo import ZoneInfo

NOW = datetime(2026, 10, 14, 10, 20, tzinfo=ZoneInfo("Asia/Shanghai"))

CFG = {
    "version": "v1.11",
    "buy": {"max_day_chg": 7.0, "max_positions": 5, "amount_per_trade": 100000},
    "sell": {"take_profit": .1, "stop_loss": -.06},
    "execution": {
        "signal": {"entry_threshold": 62, "vwap_band": {"low": .995, "high": 1.03},
                   "weights": {"trend": 25, "intraday": 25, "relative": 20, "theme": 15, "liquidity": 15}},
        "regime_policy": {"cautious": {"statuses": ["分歧"], "exposure": .5, "min_score": 70, "max_positions": 2}},
    },
}


def bar(day, close, volume=1000, high=None, low=None, open_=None, source="sina"):
    high = close * 1.01 if high is None else high
    low = close * .99 if low is None else low
    open_ = close if open_ is None else open_
    return {"time": day, "open": open_, "high": high, "low": low, "close": close,
            "volume": volume, "amount": close * volume,
            "meta": {"source": source, "stale": False, "fetched_at": NOW.isoformat(),
                     "available_fields": ["volume_shares"]}}


def daily(rising=True, n=25):
    start = datetime(2026, 9, 19)
    rows = []
    for i in range(n):
        day = (start + timedelta(days=i)).date().isoformat() + "T00:00:00+08:00"
        close = 10 + i * 0.1 if rising else 13 - i * 0.12
        rows.append(bar(day, close))
    return rows


def minute(price=12.6):
    rows = []
    start = datetime(2026, 10, 14, 9, 35, tzinfo=NOW.tzinfo)
    for i in range(10):
        clock = (start + timedelta(minutes=5 * i)).isoformat()
        rows.append(bar(clock, price - 0.05 + i * 0.01))
    return rows


def quote(price=12.6, change=None, name="样本"):
    previous = 12.0
    return {"symbol": "600001.SH", "name": name, "price": price, "previous_close": previous,
            "open": 12.0, "high": max(price, 12.2), "change_percent": change if change is not None else (price / previous - 1) * 100,
            "trade_time": "2026-10-14T10:15:00+08:00",
            "meta": {"source": "sina", "stale": False, "fetched_at": NOW.isoformat()}}


def context(ai=None):
    return {"now": NOW, "today": "2026-10-14", "previous_day": "2026-10-13", "cfg": CFG,
            "theme": {"change_percent": 2.0, "rising_nodes": 5, "falling_nodes": 2,
                      "leader_rank": 2, "rank": 1},
            "pool_change_median": 1.0, "ai": ai or {}}


class SignalEngineTests(unittest.TestCase):
    def test_strong_setup_scores_above_threshold(self):
        result = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(), minute(),
                                        daily(), context())
        self.assertEqual(result["blockers"], [])
        self.assertGreaterEqual(result["score"], 70)
        self.assertGreater(result["layers"]["trend"]["score"], 20)
        self.assertGreater(result["layers"]["intraday"]["score"], 20)

    def test_weak_trend_scores_low(self):
        result = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(11.4),
                                        minute(11.4), daily(rising=False), context())
        self.assertLess(result["score"], 60)

    def test_sealed_limit_up_is_blocked(self):
        result = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(13.2, 10.0),
                                        minute(13.2), daily(), context())
        self.assertIn("sealed limit-up", result["blockers"])

    def test_falling_knife_is_blocked(self):
        result = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(11.5, -4.2),
                                        minute(11.5), daily(), context())
        self.assertIn("P4 falling knife", result["blockers"])

    def test_far_above_vwap_is_blocked(self):
        result = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(13.3, 10.8),
                                        minute(12.8), daily(), context())
        self.assertIn("P8 VWAP gate", result["blockers"])

    def test_ai_veto_and_bonus(self):
        veto = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(), minute(),
                                      daily(), context({"veto": True, "delta": 0}))
        self.assertIn("AI veto", veto["blockers"])
        bonus = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(), minute(),
                                       daily(), context({"delta": 12, "status": "admit"}))
        base = signal_engine.evaluate({"symbol": "600001.SH", "name": "样本"}, quote(), minute(),
                                      daily(), context())
        self.assertEqual(bonus["score"], min(100, base["score"] + 12))

    def test_early_session_and_lunch_break_do_not_misreport_intraday_unavailable(self):
        # 09:40 -> 1 completed 5m bar (09:35) is valid
        now_early = datetime(2026, 10, 14, 9, 40, tzinfo=NOW.tzinfo)
        early_bars = [bar(datetime(2026, 10, 14, 9, 35, tzinfo=NOW.tzinfo).isoformat(), 12.6)]
        early_bars[0]["meta"]["fetched_at"] = now_early.isoformat()
        im_early, err_early = signal_engine.intraday_metrics(early_bars, 12.6, now_early, "2026-10-14")
        self.assertIsNone(err_early)
        self.assertEqual(im_early["bars"], 1)

        # 09:45 -> 2 completed 5m bars (09:35, 09:40) is valid
        now_0945 = datetime(2026, 10, 14, 9, 45, tzinfo=NOW.tzinfo)
        bars_0945 = [
            bar(datetime(2026, 10, 14, 9, 35, tzinfo=NOW.tzinfo).isoformat(), 12.5),
            bar(datetime(2026, 10, 14, 9, 40, tzinfo=NOW.tzinfo).isoformat(), 12.6),
        ]
        for b in bars_0945:
            b["meta"]["fetched_at"] = now_0945.isoformat()
        im_0945, err_0945 = signal_engine.intraday_metrics(bars_0945, 12.6, now_0945, "2026-10-14")
        self.assertIsNone(err_0945)
        self.assertEqual(im_0945["bars"], 2)

        # 13:02 -> last bars at 11:15..11:30 across lunch break should not report unavailable
        now_1302 = datetime(2026, 10, 14, 13, 2, tzinfo=NOW.tzinfo)
        bars_lunch = [
            bar(datetime(2026, 10, 14, 11, 15 + i * 5, tzinfo=NOW.tzinfo).isoformat(), 12.5 + i * 0.02)
            for i in range(4)
        ]
        for b in bars_lunch:
            b["meta"]["fetched_at"] = now_1302.isoformat()
        im_lunch, err_lunch = signal_engine.intraday_metrics(bars_lunch, 12.6, now_1302, "2026-10-14")
        self.assertIsNone(err_lunch)
        self.assertEqual(im_lunch["bars"], 4)

        # Genuinely stale bar (last bar 11:10 at 13:02 -> effective gap > 600s) still fails
        base_stale = datetime(2026, 10, 14, 10, 55, tzinfo=NOW.tzinfo)
        bars_stale = [
            bar((base_stale + timedelta(minutes=5 * i)).isoformat(), 12.5)
            for i in range(4)
        ]
        for b in bars_stale:
            b["meta"]["fetched_at"] = now_1302.isoformat()
        im_stale, err_stale = signal_engine.intraday_metrics(bars_stale, 12.5, now_1302, "2026-10-14")
        self.assertIsNone(im_stale)
        self.assertEqual(err_stale, "intraday bars unavailable")

    def test_pullback_and_lurking_candidates_score_properly(self):
        # Pullback daily series: earlier strong run then mild 3-day shrunk pullback holding above MA20/VWAP10
        start = datetime(2026, 9, 19)
        pb_daily = []
        closes = [10.0 + i * 0.12 for i in range(21)] + [12.30, 12.15, 12.05, 12.10]
        vols = [2000] * 21 + [1100, 1000, 950, 980]
        for i, (c, v) in enumerate(zip(closes, vols)):
            day = (start + timedelta(days=i)).date().isoformat() + "T00:00:00+08:00"
            pb_daily.append(bar(day, c, volume=v))
        pb_minute = [
            bar((datetime(2026, 10, 14, 9, 35, tzinfo=NOW.tzinfo) + timedelta(minutes=5 * i)).isoformat(),
                12.08 + i * 0.01, volume=1000 + i * 50)
            for i in range(10)
        ]
        pb_quote = quote(price=12.18, change=(12.18 / 12.10 - 1) * 100)
        pb_quote["previous_close"] = 12.10
        ctx = {**context(), "theme": None}

        instock_stock = {
            "symbol": "600001.SH",
            "name": "回踩样本",
            "route": "instock_pullback",
            "instock_playbook": "pullback",
            "instock_pattern": "放量异动洗盘后回踩翻红",
            "instock_labels": ["均线多头", "放量上涨"],
            "instock_bonus": 8,
            "instock_reclaimed": True,
        }
        plain_stock = {"symbol": "600001.SH", "name": "普通样本"}

        res_pb = signal_engine.evaluate(instock_stock, pb_quote, pb_minute, pb_daily, ctx)
        res_plain = signal_engine.evaluate(plain_stock, pb_quote, pb_minute, pb_daily, ctx)
        self.assertEqual(res_pb["blockers"], [])
        self.assertEqual(res_pb["route"], "instock_pullback")
        self.assertEqual(res_pb["playbook"], "pullback")
        self.assertGreaterEqual(res_pb["score"], 65)
        self.assertGreater(res_pb["score"], res_plain["score"])
        self.assertEqual(res_pb["strategy_bonus"], 8)


if __name__ == "__main__":
    unittest.main()
