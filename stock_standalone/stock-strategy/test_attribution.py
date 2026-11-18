from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

import attribution

NOW = datetime(2026, 10, 21, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def evaluation(symbol="600001.SH", score=72):
    return {"symbol": symbol, "score": score, "raw_score": score,
            "metrics": {"price": 10.0}, "blockers": ["P8 VWAP gate"],
            "layers": {"trend": {"score": 20}}, "ai": {"status": "neutral"}}


def bars():
    rows = []
    closes = [10.0, 10.2, 10.5, 11.0, 11.5, 12.0]
    start = datetime(2026, 10, 14)
    for index, close in enumerate(closes):
        day = (start + timedelta(days=index)).date().isoformat()
        rows.append({"time": day + "T00:00:00+08:00", "close": close, "high": close,
                     "low": close, "open": close, "volume": 1000, "amount": close * 1000,
                     "meta": {"source": "test", "stale": False}})
    return rows


class AttributionTests(unittest.TestCase):
    def test_settle_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = attribution.connect(str(Path(tmp) / "account.db"))
            try:
                day = datetime(2026, 10, 14, 10, 0, tzinfo=NOW.tzinfo)
                attribution.record(db, day, evaluation(), "blocked", "P8 VWAP gate", "cautious", 70)
                api = lambda path: {"data": bars()}
                updated = attribution.settle(db, api, NOW)
                self.assertEqual(updated, 1)
                summary = attribution.summary(db, NOW)
                self.assertEqual(summary["samples"], 1)
                self.assertEqual(summary["settled"], 1)
                self.assertAlmostEqual(summary["blockers"][0]["avg"], 0.10, places=6)
                self.assertEqual(summary["blockers"][0]["reason"], "P8 VWAP gate")
            finally:
                db.close()

    def test_priority_prevents_downgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = attribution.connect(str(Path(tmp) / "account.db"))
            try:
                day = datetime(2026, 10, 14, 10, 0, tzinfo=NOW.tzinfo)
                attribution.record(db, day, evaluation(), "filled", "", "attack", 60)
                attribution.record(db, day, evaluation(), "blocked", "P8 VWAP gate", "attack", 60)
                row = db.execute("SELECT status FROM decisions").fetchone()
                self.assertEqual(row[0], "filled")
            finally:
                db.close()

    def test_sync_closed_trades_and_route_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = attribution.connect(str(Path(tmp) / "account.db"))
            try:
                day = datetime(2026, 10, 14, 10, 0, tzinfo=NOW.tzinfo)
                ev_pb = {**evaluation("600001.SH", 78), "route": "instock_pullback", "blockers": []}
                ev_lu = {**evaluation("000001.SZ", 74), "route": "limit_up", "blockers": []}
                attribution.record(db, day, ev_pb, "filled", "score_admitted", "attack", 60, route="instock_pullback")
                attribution.record(db, day, ev_lu, "filled", "score_admitted", "attack", 60, route="limit_up")

                closed = [
                    {
                        "trade_id": "2026-10-14:600001.SH", "symbol": "600001.SH", "route": "instock_pullback",
                        "buy_date": "2026-10-14", "sell_date": "2026-10-16",
                        "buy_price": 10.0, "sell_price": 10.6, "shares": 500, "pnl": 300.0, "reason": "take_profit",
                    },
                    {
                        "trade_id": "2026-10-14:000001.SZ", "symbol": "000001.SZ", "route": "limit_up",
                        "buy_date": "2026-10-14", "sell_date": "2026-10-15",
                        "buy_price": 20.0, "sell_price": 19.0, "shares": 500, "pnl": -500.0, "reason": "stop_loss",
                    },
                ]
                self.assertEqual(attribution.sync_closed_trades(db, closed, NOW), 2)
                # Idempotent backfill
                self.assertEqual(attribution.sync_closed_trades(db, closed, NOW), 2)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 2)

                cohorts = {"enter": {"strategy": "enter", "label": "放量上涨", "samples": 10, "win": 0.7, "avg": 0.025}}
                s = attribution.summary(db, NOW, instock_scan={"cohorts": cohorts})
                by_route = {r["route"]: r for r in s["routes"]}
                self.assertEqual(by_route["instock_pullback"]["trade_n"], 1)
                self.assertEqual(by_route["instock_pullback"]["trade_win"], 1.0)
                self.assertEqual(by_route["limit_up"]["trade_n"], 1)
                self.assertEqual(by_route["limit_up"]["trade_win"], 0.0)
                self.assertEqual(s["instock_cohorts"], cohorts)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
