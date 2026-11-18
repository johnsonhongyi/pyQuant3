from datetime import datetime
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from zoneinfo import ZoneInfo

import optimizer

NOW = datetime(2026, 10, 31, 16, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
CFG = {
    "version": "v1.11",
    "buy": {"max_day_chg": 7.0},
    "sell": {"stop_loss": -0.06, "take_profit": 0.10},
    "execution": {
        "signal": {"entry_threshold": 62, "vwap_band": {"low": .995, "high": 1.03}},
        "regime_policy": {"cautious": {"exposure": .5}},
        "optimizer": {"mode": "auto", "min_samples": 8, "cooldown_days": 3,
                      "max_daily_changes": 1, "rollback_loss_pct": .02,
                      "rollback_trades": 5, "pause_days": 5},
    },
}


def summary(blockers=None, trades=None, buckets=None, regimes=None):
    return {"settled": 20, "samples": 20, "blockers": blockers or [], "trades": trades or {"n": 0},
            "buckets": buckets or [], "regimes": regimes or []}


class OptimizerTests(unittest.TestCase):
    def test_vwap_band_widens_with_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = str(Path(tmp) / "account.db")
            db = sqlite3.connect(str(Path(tmp) / "loop.db"))
            try:
                state = {"initial_cash": 500000}
                result = optimizer.run(db, state, CFG, NOW, account, summary(
                    blockers=[{"reason": "P8 VWAP gate", "n": 12, "win": .70, "avg": .03}]))
                self.assertEqual(result["status"], "applied")
                self.assertEqual(result["proposal"]["key"], "execution.signal.vwap_band.high")
                params = optimizer.load_params(account)
                self.assertAlmostEqual(params["overrides"]["execution.signal.vwap_band.high"], 1.035)
                merged = optimizer.apply_overrides(CFG, params)
                self.assertAlmostEqual(merged["execution"]["signal"]["vwap_band"]["high"], 1.035)
                self.assertEqual(merged["runtime_version"], "v1.11+opt.1")
            finally:
                db.close()

    def test_regime_threshold_tightens_when_high_bucket_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = str(Path(tmp) / "account.db")
            db = sqlite3.connect(str(Path(tmp) / "loop.db"))
            try:
                state = {"initial_cash": 500000}
                result = optimizer.run(db, state, CFG, NOW, account, summary(
                    buckets=[{"bucket": "80+", "n": 10, "win": .70, "avg": .03},
                             {"bucket": "60-69", "n": 10, "win": .30, "avg": -.02}]))
                self.assertEqual(result["status"], "applied")
                self.assertEqual(result["proposal"]["key"], "execution.regime_policy.cautious.min_score")
                self.assertEqual(result["proposal"]["new"], 72)
            finally:
                db.close()

    def test_stop_only_tightens(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = str(Path(tmp) / "account.db")
            db = sqlite3.connect(str(Path(tmp) / "loop.db"))
            try:
                state = {"initial_cash": 500000}
                result = optimizer.run(db, state, CFG, NOW, account, summary(
                    trades={"n": 10, "win_rate": .30, "avg_pnl": -1200, "profit_factor": .5}))
                self.assertEqual(result["status"], "applied")
                self.assertEqual(result["proposal"]["key"], "sell.stop_loss")
                self.assertAlmostEqual(result["proposal"]["new"], -0.055)
            finally:
                db.close()

    def test_drawdown_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = str(Path(tmp) / "account.db")
            Path(account).write_bytes(b"")
            (Path(tmp) / "params.json").write_text(json.dumps({
                "version": "v1.11+opt.1", "base_version": "v1.11",
                "overrides": {"sell.stop_loss": -0.055}, "applied_at": "2026-10-01T16:00:00+08:00",
            }), encoding="utf-8")
            db = sqlite3.connect(str(Path(tmp) / "loop.db"))
            try:
                db.execute("""CREATE TABLE IF NOT EXISTS trades(trade_id TEXT PRIMARY KEY, symbol TEXT, buy_date TEXT,
                              sell_date TEXT, buy_price REAL, sell_price REAL, shares INTEGER, pnl REAL, reason TEXT,
                              score INTEGER, regime TEXT, layers TEXT, mfe REAL, mae REAL, at TEXT)""")
                for index in range(5):
                    db.execute("INSERT INTO trades(trade_id,symbol,sell_date,pnl) VALUES(?,?,?,?)",
                               ("t%d" % index, "600001.SH", "2026-10-2%d" % (index + 1), -3000))
                state = {"initial_cash": 500000}
                result = optimizer.run(db, state, CFG, NOW, account, summary())
                self.assertEqual(result["status"], "rolled_back")
                self.assertEqual(optimizer.load_params(account)["overrides"], {})
            finally:
                db.close()

    def test_route_weights_tune_down_weak_limit_up_and_up_strong_instock(self):
        import attribution
        with tempfile.TemporaryDirectory() as tmp:
            account = str(Path(tmp) / "account.db")
            db = attribution.connect(account)
            try:
                cfg = {
                    **CFG,
                    "execution": {
                        **CFG["execution"],
                        "signal": {
                            **CFG["execution"]["signal"],
                            "route_weights": {"limit_up": 0, "instock_pullback": 8, "instock_keep_increasing": 8},
                        },
                    },
                }
                state = {"initial_cash": 500000}
                # 1. Weak limit_up route lowers route_weights.limit_up
                s_weak_lu = {
                    **summary(),
                    "routes": [
                        {"route": "limit_up", "n": 8, "win": 0.25, "avg": -0.02,
                         "trade_n": 5, "trade_win": 0.20, "trade_avg_pnl": -800.0},
                    ],
                }
                res1 = optimizer.run(db, state, cfg, NOW, account, s_weak_lu)
                self.assertEqual(res1["status"], "applied")
                self.assertEqual(res1["proposal"]["key"], "execution.signal.route_weights.limit_up")
                self.assertEqual(res1["proposal"]["new"], -2)

                # 2. Next day: strong instock_pullback raises route_weights.instock_pullback
                next_day = datetime(2026, 11, 2, 16, 10, tzinfo=NOW.tzinfo)
                s_strong_pb = {
                    **summary(),
                    "routes": [
                        {"route": "instock_pullback", "n": 7, "win": 0.71, "avg": 0.032,
                         "trade_n": 4, "trade_win": 0.75, "trade_avg_pnl": 1200.0},
                    ],
                }
                res2 = optimizer.run(db, state, cfg, next_day, account, s_strong_pb)
                self.assertEqual(res2["status"], "applied")
                self.assertEqual(res2["proposal"]["key"], "execution.signal.route_weights.instock_pullback")
                self.assertEqual(res2["proposal"]["new"], 10)

                merged = optimizer.apply_overrides(cfg, optimizer.load_params(account))
                self.assertEqual(merged["execution"]["signal"]["route_weights"]["limit_up"], -2)
                self.assertEqual(merged["execution"]["signal"]["route_weights"]["instock_pullback"], 10)
            finally:
                db.close()

    def test_hold_and_collecting_re_evaluate_same_day_until_applied(self):
        import attribution
        with tempfile.TemporaryDirectory() as tmp:
            account = str(Path(tmp) / "account.db")
            db = attribution.connect(account)
            try:
                state = {"initial_cash": 500000}
                t1 = datetime(2026, 11, 18, 15, 5, tzinfo=NOW.tzinfo)
                res_collect = optimizer.run(db, state, CFG, t1, account, {"settled": 2, "trades": {"n": 0}})
                self.assertEqual(res_collect["status"], "collecting")

                t2 = datetime(2026, 11, 18, 15, 10, tzinfo=NOW.tzinfo)
                res_hold = optimizer.run(db, state, CFG, t2, account, summary())
                self.assertEqual(res_hold["status"], "hold")

                t3 = datetime(2026, 11, 18, 16, 40, tzinfo=NOW.tzinfo)
                res_apply = optimizer.run(db, state, CFG, t3, account, summary(
                    trades={"n": 17, "win_rate": 0.353, "avg_pnl": -1350, "profit_factor": 0.4}
                ))
                self.assertEqual(res_apply["status"], "applied")
                self.assertEqual(res_apply["proposal"]["key"], "sell.stop_loss")

                t4 = datetime(2026, 11, 18, 16, 45, tzinfo=NOW.tzinfo)
                res_locked = optimizer.run(db, state, CFG, t4, account, summary(
                    trades={"n": 17, "win_rate": 0.353, "avg_pnl": -1350, "profit_factor": 0.4}
                ))
                self.assertEqual(res_locked["status"], "applied")
                self.assertEqual(res_locked["reason"], "今日已运行")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
