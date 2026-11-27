# -*- coding: utf-8 -*-
import sqlite3
import time

import numpy as np
import pandas as pd

from ats.fusion.hot_pool import HotPoolCalibratedConfig, HotPoolState, StockSeatState
from ats.fusion.market_tide import MINUTES, TideDay
from ats.resonance_funnel import ResonanceFunnelController, evaluate_v3_entry_routes
from ats.unified_signal_ledger import UnifiedSignalLedger, evaluate_post_entry_exit_advice


def test_package_d_zero_time_travel_invariants(tmp_path):
    """门禁 1：零时间穿越（潮汐拒绝未来 observed > seconds 及跨午休拼窗；补价拒绝未来价）。"""
    members = {f"300{i:03d}": (f"股{i}", "CPO") for i in range(10)}
    td = TideDay("2026-11-26", members, "2026-11-25")

    # 1.1 观察时刻晚于截面可见时刻 -> 严格拒收
    s10 = int(MINUTES[10]) * 60 + 59
    inserted = td.insert(np.array([0]), np.array([s10]), np.array([10.5]), observed=np.array([s10 + 30]))
    assert inserted == 0

    # 1.2 午休跨段不拼窗（11:30 为 slot 120，13:00 为 slot 121）：13:02 (slot 123) 不能拿 11:27 的报价拼 5m 窗口
    s_am_last = int(MINUTES[120]) * 60 + 30
    s_pm_3 = int(MINUTES[123]) * 60 + 59
    idx = np.arange(10)
    td.insert(idx, np.full(10, s_am_last), np.full(10, 10.0))
    td.insert(idx, np.full(10, s_pm_3), np.full(10, 10.5))
    td.calculate()
    assert np.isnan(td.heat[123, 0])

    # 1.3 台账补价严格拒绝未来价
    ts_db = tmp_path / "trading_signals.db"
    with sqlite3.connect(str(ts_db)) as conn:
        conn.execute("CREATE TABLE live_signal_history (timestamp TEXT, code TEXT, price REAL)")
        conn.execute("INSERT INTO live_signal_history VALUES (?, ?, ?)", ("2026-11-26 14:35:00", "300000", 88.88))
        conn.commit()
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "spool")
    resolver = ledger._build_price_resolver(ts_db, min_day="2026-11-26", max_day="2026-11-26")
    assert resolver("2026-11-26", "300000", ts_str="2026-11-26 14:30:00") == 0.0


def test_package_d_zero_outside_zone_actionable_and_zero_duplicate_alerts(tmp_path):
    """门禁 2 & 3：零区外可买（ACTIONABLE 必在 buy_lo..buy_hi 内）与零同波双端重播。"""
    df_snap = pd.DataFrame(
        [
            {"name": "区间内", "trade": 10.06, "low": 9.95, "percent": 2.0, "vwap": 10.02, "ask1": 10.07, "ask1_vol": 120},
            {"name": "区间外", "trade": 10.30, "low": 9.98, "percent": 4.2, "vwap": 10.05, "ask1": 10.31, "ask1_vol": 80},
        ],
        index=["300502", "300308"],
    )
    contexts = {
        "300502": {
            "routes": ["hold_support", "reclaim"],
            "d0_anomaly": True,
            "support_anchor": 10.00,
            "breakout_price": 10.00,
            "support_confirmed": True,
            "reclaim_confirm_bars": 2,
            "higher_low": True,
            "same_clock_amt_ratio": 0.65,
            "rel_vs_sector": 0.4,
            "wave_id": "CPO:w1",
        },
        "300308": {
            "routes": ["hold_support"],
            "d0_anomaly": True,
            "support_anchor": 10.00,
            "support_confirmed": True,
            "same_clock_amt_ratio": 0.65,
            "rel_vs_sector": 0.4,
            "wave_id": "CPO:w1",
        },
    }

    decisions = evaluate_v3_entry_routes(df_snap, contexts, regime={"stage": "WARMING"})
    for d in decisions:
        if d.state == "ACTIONABLE":
            assert d.buy_lo <= d.ask1 <= d.buy_hi
    by_code = {d.code: d for d in decisions}
    assert by_code["300502"].state == "ACTIONABLE"
    assert by_code["300308"].state == "MISSED"

    # 同波跨端去重
    ledger_tk = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "spool")
    ledger_ats = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "spool")
    assert ledger_tk.claim_alert("300502", "v3:CPO:w1", "voice", "TK", priority_tier="P1_ACTION", trade_date="2026-11-26") is True
    assert ledger_ats.claim_alert("300502", "v3:CPO:w1", "voice", "ATS", priority_tier="P1_ACTION", trade_date="2026-11-26") is False


def test_package_d_zero_p0_miss_and_hot_pool_noise_reduction(monkeypatch):
    """门禁 4：零原 P0 漏报（10cm -3.5% / 20cm -5.0%）、板块分歧不误杀、热榜降噪 ≥95%。"""
    # 4.1 10cm 与 20cm 原 P0 保护零漏报
    assert evaluate_post_entry_exit_advice("000001", 10.0, 9.65, days_held=1, hhmm_int=931)["priority"] == "P0_PROTECT"
    assert evaluate_post_entry_exit_advice("300502", 100.0, 95.0, days_held=1, hhmm_int=931)["priority"] == "P0_PROTECT"
    # 板块分歧但个股守支撑与 VWAP -> 绝不误杀
    div = evaluate_post_entry_exit_advice(
        "002281", 78.3, 85.0, vwap=82.2, support_anchor=81.0, sector_weakening=True, days_held=1, hhmm_int=1127
    )
    assert div["action"] == "HOLD" and div["holding_state"] == "HOLD_DIVERGENCE"

    # 4.2 模拟 100 次热榜纯席位变动 + 2 次形态确认，核对噪声削减 >= 95%
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: True)
    hp = HotPoolState(config=HotPoolCalibratedConfig())
    hp.current_trade_date = "2026-11-27"
    sent = []
    hp.alert_callback = lambda c, n, r: (sent.append((c, n, r)), True)[1]

    for i in range(100):
        c = f"30{i:04d}"
        st = StockSeatState(code=c, seat="TREND_WATCH", trade_date="2026-11-27", price=12.0)
        hp._emit_alert("FIRST_OBSERVED_TREND", st, time.time(), "10v_structure_reclaim", 12.0)
    for c in ("002281", "300502"):
        st = StockSeatState(code=c, seat="CORE_LEADER", trade_date="2026-11-27", price=20.0)
        hp._emit_alert("OPEN_LOW_VWAP_CONFIRMED", st, time.time(), "open_low_vwap_confirmed", 20.0)

    assert len(hp.alerts_log) == 102
    assert len(sent) == 2  # 降噪率 (100/102) ≈ 98% >= 95%
