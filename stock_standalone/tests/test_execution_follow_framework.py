# -*- coding: utf-8 -*-
"""
tests/test_execution_follow_framework.py
----------------------------------------
实盘跟单多日 VWAP 分时策略框架、仓位迭代状态机、性能基准与 Qt6 UI 管理器专项测试。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ats.execution_follow.contracts import (
    ACT_BUY_TRIGGER,
    ACT_EXIT_ALL,
    ACT_HOLD,
    ACT_REDUCE_33,
    ACT_REDUCE_50,
    ACT_WATCH,
    DAILY_ZONE_BEAR_PRESSURE,
    DAILY_ZONE_HIGH_EXHAUSTION,
    DAILY_ZONE_LOW_REVERSAL,
    DAILY_ZONE_MID_TREND,
    PHASE_CLOSED,
    PHASE_EXIT_URGENT,
    PHASE_EXIT_URGENT_RESIDUAL,
    PHASE_HOLDING,
    PHASE_REDUCED_1,
    PHASE_T0_LOCKED,
    URG_P0,
    URG_P1,
    DailyContext,
    FollowPositionState,
    IntradayBar,
    MultiDayVWAPFeatures,
    round_sell_shares,
)
from ats.execution_follow.feature_engine import IncrementalVWAPFeatureEngine
from ats.execution_follow.position_manager import (
    DisciplineEscalator,
    FollowPositionManager,
)
from ats.execution_follow.ramdisk_tdx_feed import (
    RamdiskTdxDataFeed,
    build_daily_context_from_df,
)
from ats.execution_follow.strategies.vwap_structure_strategy import (
    VWAPMultiDayStructureStrategy,
)
from ats.execution_follow.strategy_base import StrategyRegistry


def _make_daily(
    code: str = "002384",
    *,
    zone: str = DAILY_ZONE_MID_TREND,
    td_sell: int = 0,
    consec_up: int = 0,
    prev_close: float = 73.0,
    prev_low: float = 71.0,
    base_vw: float = 73.0,
    support_today: float = 0.0,
    resist_today: float = 0.0,
) -> DailyContext:
    vol_day = 1_000_000.0
    return DailyContext(
        code=code,
        asof_date="2026-12-15",
        daily_zone=zone,
        td_sell=td_sell,
        consecutive_up_days=consec_up,
        capital_shares=100_000_000.0,
        avg_vol_5d=vol_day,
        avg_turnover_5d=1.0,
        support_today=support_today,
        resist_today=resist_today,
        prev_close=prev_close,
        prev_high=prev_close * 1.02,
        prev_low=prev_low,
        prev_vwap=base_vw,
        hist_pv_by_k={k: base_vw * vol_day * k for k in (2, 4, 9, 19)},
        hist_vol_by_k={k: vol_day * k for k in (2, 4, 9, 19)},
        is_valid=True,
    )


def _make_feat(code: str = "002384", **kw) -> MultiDayVWAPFeatures:
    defaults = dict(
        code=code,
        name=code,
        trade_date="2026-12-16",
        hhmm_int=1450,
        freshness="LIVE_TDX",
        is_valid=True,
        price=74.0,
        open=73.2,
        high=74.2,
        low=73.0,
        prev_close=73.0,
        day_pct=1.37,
        vw_today=73.6,
        vw_prev=73.0,
        v3=73.4,
        v5=73.3,
        v10=73.2,
        v20=73.1,
        vw_slope_5m=0.05,
        vw_slope_15m=0.08,
        vwap_bias_pct=0.54,
        v3_bias_pct=0.82,
        v5_bias_pct=0.95,
        band_spread_pct=0.41,
        is_bull_stack=True,
        is_bear_stack=False,
        minutes_above_vw=20,
        minutes_below_vw=0,
        vwap_reject_count=0,
        lower_high_count=0,
        drawdown_from_day_high_pct=0.27,
        turnover_pct=1.5,
        virtual_turnover_ratio=1.5,
        obv_val=100.0,
        maobv_val=80.0,
        obv_slope_5m=2.0,
        obv_below_maobv=False,
        obv_top_divergence=False,
        daily=_make_daily(code),
    )
    defaults.update(kw)
    return MultiDayVWAPFeatures(**defaults)


def test_t1_invariant_and_missing_vwap_no_fabrication():
    strat = VWAPMultiDayStructureStrategy()
    pos_t0 = FollowPositionState(
        code="002129", name="TCL中环", cost_price=8.20,
        initial_shares=1000, current_shares=1000, sellable_shares=0,
        buy_date="2026-12-21", days_held=0, phase=PHASE_T0_LOCKED,
    )
    # 即使暴跌 -8%，T+0 锁定也绝不能生成卖出指令
    feat_crash = _make_feat("002129", price=7.50, vw_today=7.90, v3=8.00, vw_slope_15m=-0.2)
    sig = strat.evaluate_position(pos_t0, feat_crash, now_ts=1000.0)
    assert sig.action == ACT_HOLD
    assert not sig.is_sell_action
    assert sig.rule_id == "T0_LOCKED_HOLD"

    # 缺失成交额/量时绝不伪造 vw=0
    eng = IncrementalVWAPFeatureEngine()
    bad_feat = eng.update_quote({"code": "002129", "price": 8.0, "high": 8.1, "low": 7.9, "vol_shares": 0, "amount_yuan": 0})
    assert bad_feat.is_valid is False
    assert bad_feat.vw_today == 0.0


def test_round_sell_shares_by_board():
    assert round_sell_shares("002129", 24600, 0.5) == 12300
    assert round_sell_shares("002129", 24600, 1.0) == 24600
    assert round_sell_shares("002384", 3000, 1.0 / 3.0) == 1000
    assert round_sell_shares("688525", 4067, 1.0) == 4067
    assert round_sell_shares("688525", 4067, 0.5) == 2034


def test_four_real_cases_causal_rules():
    strat = VWAPMultiDayStructureStrategy()

    # 1. 002384 东山精密：低位粘合启动买点 + 冲高破VW减1/3 + 减后续弱清仓
    f_launch = _make_feat("002384", hhmm_int=1455, daily=_make_daily("002384", zone=DAILY_ZONE_LOW_REVERSAL))
    sig_buy = strat.evaluate_entry(f_launch, now_ts=1000.0)
    assert sig_buy.action == ACT_BUY_TRIGGER
    assert sig_buy.rule_id == "B1_CONVERGENCE_LAUNCH"

    pos_ds = FollowPositionState(
        code="002384", name="东山精密", cost_price=74.08,
        initial_shares=3000, current_shares=3000, sellable_shares=3000,
        buy_date="2026-12-15", days_held=2, phase=PHASE_HOLDING,
        highest_price_since_entry=84.5, peak_pnl_pct=14.0,
    )
    f_tp = _make_feat(
        "002384", hhmm_int=1455, price=81.84, high=84.5, vw_today=82.4,
        v3=79.5, v5=77.0, minutes_below_vw=5, obv_top_divergence=True, obv_below_maobv=True,
    )
    sig_tp = strat.evaluate_position(pos_ds, f_tp, now_ts=2000.0)
    assert sig_tp.action == ACT_REDUCE_33
    assert sig_tp.suggested_shares == 1000

    pos_ds.phase = PHASE_REDUCED_1
    pos_ds.current_shares = 2000
    pos_ds.sellable_shares = 2000
    f_follow = _make_feat("002384", hhmm_int=1415, price=78.40, vw_today=79.60, v3=78.80, minutes_below_vw=20)
    sig_exit = strat.evaluate_position(pos_ds, f_follow, now_ts=3000.0)
    assert sig_exit.action == ACT_EXIT_ALL
    assert sig_exit.rule_id == "S2_REDUCED_FOLLOW_EXIT"

    # 2. 002129 TCL中环：九转追高拦截 + 反抽受阻双黄圈减半 + 破3V清仓 + 尾仓必清
    f_chase = _make_feat(
        "002129", hhmm_int=1450, price=8.20, vw_today=8.10, vwap_bias_pct=1.23,
        v5=7.80, v5_bias_pct=5.13,
        daily=_make_daily("002129", zone=DAILY_ZONE_HIGH_EXHAUSTION, td_sell=8, consec_up=7),
    )
    sig_veto = strat.evaluate_entry(f_chase, now_ts=1000.0)
    assert sig_veto.action == ACT_WATCH
    assert sig_veto.rule_id == "B0_ANTI_CHASE_VETO"

    pos_tcl = FollowPositionState(
        code="002129", name="TCL中环", cost_price=8.20,
        initial_shares=24600, current_shares=24600, sellable_shares=24600,
        buy_date="2026-12-21", days_held=1, phase=PHASE_HOLDING,
    )
    f_rej = _make_feat(
        "002129", hhmm_int=1330, price=8.13, vw_today=8.16, v3=8.11,
        vw_slope_15m=-0.05, vwap_reject_count=2, lower_high_count=2,
        last_reject_price=8.16, last_reject_hhmm="13:20", obv_below_maobv=True,
    )
    sig_rej = strat.evaluate_position(pos_tcl, f_rej, now_ts=2000.0)
    assert sig_rej.action == ACT_REDUCE_50
    assert sig_rej.rule_id == "S1_VWAP_REJECT_EXHAUST"
    assert sig_rej.suggested_shares == 12300

    f_brk = _make_feat(
        "002129", hhmm_int=1015, price=8.00, vw_today=8.06, v3=8.11,
        vw_slope_15m=-0.10, minutes_below_vw=10, obv_below_maobv=True,
    )
    sig_brk = strat.evaluate_position(pos_tcl, f_brk, now_ts=3000.0)
    assert sig_brk.action == ACT_EXIT_ALL
    assert sig_brk.rule_id == "S2_VWAP_OBV_BREAK"

    # 3. 002307 北新路桥：空头排列禁止接飞刀
    f_bear = _make_feat(
        "002307", hhmm_int=1450, price=2.58, vw_today=2.59, v3=2.62, v5=2.66,
        is_bull_stack=False, is_bear_stack=True,
        daily=_make_daily("002307", zone=DAILY_ZONE_BEAR_PRESSURE),
    )
    sig_bear = strat.evaluate_entry(f_bear, now_ts=1000.0)
    assert sig_bear.action == ACT_WATCH
    assert sig_bear.rule_id == "B0_BEAR_STACK_VETO"

    # 4. 002281 光迅科技：结构完好防卖飞
    pos_gx = FollowPositionState(
        code="002281", name="光迅科技", cost_price=78.88,
        initial_shares=7300, current_shares=7300, sellable_shares=7300,
        buy_date="2026-11-25", days_held=2, phase=PHASE_HOLDING,
    )
    f_strong = _make_feat("002281", hhmm_int=1330, price=85.5, vw_today=84.2, v3=82.0, vw_slope_15m=0.12, obv_below_maobv=False)
    sig_hold = strat.evaluate_position(pos_gx, f_strong, now_ts=2000.0)
    assert sig_hold.action == ACT_HOLD
    assert sig_hold.rule_id == "HOLD_STRONG_PROTECT"


def test_position_fsm_residual_lock_and_discipline(tmp_path: Path):
    mgr = FollowPositionManager(
        state_path=tmp_path / "pos.json",
        audit_log_path=tmp_path / "audit.jsonl",
        observer_lot_max_shares=100,
    )
    mgr.upsert_position(code="002129", name="TCL中环", cost_price=8.20, shares=24600, buy_date="2026-12-21", today_str="2026-12-23")
    mgr.upsert_position(code="002281", name="光迅科技", cost_price=78.88, shares=100, buy_date="2026-11-25", today_str="2026-12-23")
    obs = mgr.get_position("002281")
    assert obs is not None and obs.is_observer_lot is True

    strat = VWAPMultiDayStructureStrategy()
    pos = mgr.get_position("002129")
    sig_exit = strat.evaluate_position(
        pos,
        _make_feat("002129", price=8.00, vw_today=8.06, v3=8.11, vw_slope_15m=-0.10, minutes_below_vw=10, obv_below_maobv=True),
        now_ts=1000.0,
    )
    assert sig_exit.action == ACT_EXIT_ALL
    pos = mgr.update_signal_state("002129", sig_exit, current_price=8.00, now_ts=1000.0)
    assert pos.phase == PHASE_EXIT_URGENT

    # 仅卖出 75% (18400股)，留 6200 股侥幸尾仓 -> 必须强锁 EXIT_URGENT_RESIDUAL
    pos = mgr.confirm_execution("002129", sold_shares=18400, exec_price=7.90, now_ts=1120.0)
    assert pos.current_shares == 6200
    assert pos.phase == PHASE_EXIT_URGENT_RESIDUAL

    # 拖延代价与 90s 复鸣 + 5m 静音
    delay_sec, cost_yuan, _ = mgr.compute_delay_cost(pos, 7.43, now_ts=1300.0)
    assert delay_sec == 180.0
    assert cost_yuan < 0.0

    esc = DisciplineEscalator(repeat_interval_sec=90)
    assert esc.should_alert(pos, sig_exit, now_ts=1200.0) is True
    mgr.mark_alerted("002129", now_ts=1200.0)
    pos = mgr.get_position("002129")
    assert esc.should_alert(pos, sig_exit, now_ts=1250.0) is False
    assert esc.should_alert(pos, sig_exit, now_ts=1300.0) is True

    mgr.snooze("002129", 300, now_ts=1300.0)
    pos = mgr.get_position("002129")
    assert esc.should_alert(pos, sig_exit, now_ts=1400.0) is False

    # 补清全部残余 -> CLOSED
    pos = mgr.confirm_execution("002129", sold_shares=6200, exec_price=7.43, now_ts=1500.0)
    assert pos.phase == PHASE_CLOSED
    assert (tmp_path / "audit.jsonl").is_file()


def test_tdd_two_stage_daily_context_and_feed_isolation():
    dates = pd.date_range("2026-10-01", periods=30, freq="B").strftime("%Y-%m-%d")
    df_fast = pd.DataFrame({
        "date": dates,
        "open": np.linspace(10.0, 12.0, 30),
        "high": np.linspace(10.2, 12.3, 30),
        "low": np.linspace(9.8, 11.8, 30),
        "close": np.linspace(10.1, 12.1, 30),
        "vol": np.full(30, 1_000_000.0),
        "amount": np.linspace(10.1, 12.1, 30) * 1_000_000.0,
    })
    ctx = build_daily_context_from_df("002384", df_fast, asof_date=dates[-1], is_full=False)
    assert ctx.is_valid is True
    assert ctx.is_full_enriched is False
    assert ctx.hist_vol_by_k[2] == pytest.approx(2_000_000.0)

    calls = []
    def mock_loader(code, dl, full):
        calls.append((code, dl, full))
        df_c = df_fast.copy()
        if full:
            df_c["td_sell"] = 8
            df_c["CAPITAL"] = 100_000_000.0
        return df_c

    feed = RamdiskTdxDataFeed(daily_loader=mock_loader)
    c1 = feed.load_daily_context("002384", full=False, asof_date=dates[-1])
    c2 = feed.load_daily_context("002384", full=True, asof_date=dates[-1])
    assert c1.is_full_enriched is False
    assert c2.is_full_enriched is True and c2.td_sell == 8
    assert calls[0] == ("002384", 60, False)
    assert calls[1] == ("002384", 60, True)
    feed.close()


def test_incremental_perf_30_codes_240_frames():
    eng = IncrementalVWAPFeatureEngine()
    strat = VWAPMultiDayStructureStrategy()
    codes = [f"600{i:03d}" for i in range(30)]
    positions = {}
    for c in codes:
        eng.set_daily_context(c, _make_daily(c, base_vw=10.0))
        positions[c] = FollowPositionState(
            code=c, name=c, cost_price=10.0, initial_shares=1000,
            current_shares=1000, sellable_shares=1000, buy_date="2026-12-20",
            days_held=2, phase=PHASE_HOLDING,
        )

    base_ts = 1798162200.0
    frame_ms = []
    for step in range(240):
        t0 = time.perf_counter()
        hh = 9 + (30 + step) // 60
        mm = (30 + step) % 60
        hhmm_int = hh * 100 + mm
        for idx, c in enumerate(codes):
            px = 10.0 + np.sin((step + idx) / 10.0) * 0.2
            feat = eng.update_quote(
                {
                    "code": c, "name": c, "trade_date": "2026-12-25",
                    "hhmm_int": hhmm_int, "price": px, "open": 10.0,
                    "high": px + 0.1, "low": px - 0.1, "prev_close": 10.0,
                    "vol_shares": (step + 1) * 5000.0,
                    "amount_yuan": (step + 1) * 5000.0 * px,
                },
                now_ts=base_ts + step * 60.0,
            )
            strat.evaluate_position(positions[c], feat, base_ts + step * 60.0)
        frame_ms.append((time.perf_counter() - t0) * 1000.0)

    p95 = sorted(frame_ms)[int(len(frame_ms) * 0.95)]
    assert p95 < 2.0, f"30 codes per-frame p95={p95:.3f}ms exceeded 2.0ms budget"


def test_qt_manager_dialog_headless(tmp_path: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ats.ui.follow_strategy_manager_dialog import FollowStrategyManagerDialog

    app = QApplication.instance() or QApplication([])
    reg = StrategyRegistry(profiles_path=tmp_path / "profiles.json")
    reg.register(VWAPMultiDayStructureStrategy())
    mgr = FollowPositionManager(
        state_path=tmp_path / "pos.json",
        audit_log_path=tmp_path / "audit.jsonl",
    )
    mgr.upsert_position(code="002384", name="东山精密", cost_price=74.08, shares=3000, buy_date="2026-12-15", today_str="2026-12-17")

    feed = RamdiskTdxDataFeed(
        daily_loader=lambda code, dl, full: pd.DataFrame({
            "date": ["2026-12-14", "2026-12-15", "2026-12-16"],
            "open": [72.0, 73.0, 74.0],
            "high": [73.5, 74.5, 75.5],
            "low": [71.5, 72.5, 73.5],
            "close": [73.0, 74.0, 75.0],
            "vol": [1e6, 1.2e6, 1.1e6],
            "amount": [7.3e7, 8.88e7, 8.25e7],
        }),
        quote_fetcher=lambda codes: [{
            "code": c, "name": "东山精密", "trade_date": "2026-12-17",
            "hhmm_int": 1430, "price": 76.2, "open": 75.0, "high": 76.8, "low": 74.8,
            "last_close": 75.0, "vol": 1_500_000.0, "amount": 1.13e8,
        } for c in codes],
    )
    dlg = FollowStrategyManagerDialog(
        feed=feed, pos_manager=mgr, registry=reg,
        auto_start_timer=False,
        layout_config_path=tmp_path / "ui.json",
    )
    dlg._seeded_codes.add("002384")
    dlg._run_cycle_worker()
    app.processEvents()
    assert dlg.model.rowCount() == 1
    assert dlg.model.get_row(0)["code"] == "002384"

    # 渲染微缩双副图无异常
    dlg.mini_chart.resize(400, 220)
    dlg.mini_chart.grab()

    dlg.hide()
    assert not dlg._timer.isActive()
    dlg.close()


def test_stock_name_cache_priority_and_multiday_chart_payload():
    from ats.execution_follow.contracts import resolve_cn_stock_name

    # 纯代码/占位符绝不能覆盖真实中文简称
    assert resolve_cn_stock_name("002129", "002129") == "TCL中环"
    assert resolve_cn_stock_name("300191", "标的_300191") == "潜能恒信"
    assert resolve_cn_stock_name("002129", "自定义简称") == "自定义简称"

    # feature_engine 中纯代码 quote["name"] 不可覆盖中文名
    eng = IncrementalVWAPFeatureEngine()
    eng.update_quote({"code": "002129", "name": "TCL中环", "trade_date": "2026-12-25", "hhmm_int": 1000, "price": 7.5, "open": 7.6, "high": 7.6, "low": 7.4, "vol_shares": 100000, "amount_yuan": 750000})
    f2 = eng.update_quote({"code": "002129", "name": "002129", "trade_date": "2026-12-25", "hhmm_int": 1001, "price": 7.48, "open": 7.6, "high": 7.6, "low": 7.4, "vol_shares": 110000, "amount_yuan": 824800})
    assert f2.name == "TCL中环"

    # load_daily_context(full=False) 优先返回已缓存的 full=True 384 列上下文，且 ratio1 反推换手率非 0
    dates = pd.date_range("2026-10-01", periods=10, freq="B").strftime("%Y-%m-%d")
    df_full = pd.DataFrame({
        "date": dates,
        "open": np.full(10, 7.5),
        "high": np.full(10, 7.8),
        "low": np.full(10, 7.4),
        "close": np.full(10, 7.6),
        "vol": np.full(10, 43_424_552.0),
        "amount": np.full(10, 43_424_552.0 * 7.54),
        "ratio1": np.full(10, 1.07),
        "ratio2": np.full(10, 2.27),
        "td_buy": np.full(10, 2),
        "td_sell": np.full(10, 0),
        "support_today": np.full(10, 7.4),
        "resist_today": np.full(10, 8.0),
    })
    ctx = build_daily_context_from_df("002129", df_full, asof_date=dates[-1], is_full=True)
    assert ctx.avg_turnover_5d == pytest.approx(1.67, abs=0.01)
    assert len(ctx.recent_days_pv_vol) == 9
    assert ctx.capital_shares > 3_000_000_000.0  # 反推出真实 ~40.5亿 流通股本

    feed = RamdiskTdxDataFeed(daily_loader=lambda c, dl, full: df_full)
    c_full = feed.load_daily_context("002129", full=True, asof_date=dates[-1])
    c_fast = feed.load_daily_context("002129", full=False, asof_date=dates[-1])
    assert c_fast is c_full and c_fast.is_full_enriched is True
    feed.close()

    # 多日分时绘图 payload 必须包含滚动 v3/v5/v20 曲线、day_boxes 与 chart_signals
    bars = []
    base_ts = 1797816600.0
    for di, ds in enumerate(("2026-12-23", "2026-12-24", "2026-12-25")):
        for m in range(20):
            px = 8.10 - di * 0.25 - m * 0.005
            bars.append(IntradayBar(
                ts=base_ts + di * 86400 + m * 60,
                date=ds, hhmm=f"{9 + (30 + m) // 60:02d}:{(30 + m) % 60:02d}",
                open=px, high=px + 0.02, low=px - 0.02, close=px,
                volume=100_000.0, amount=px * 100_000.0,
            ))
    eng.set_daily_context("002129", c_full)
    eng.seed_multiday_bars("002129", bars, trade_date="2026-12-25")
    pos = FollowPositionState(code="002129", name="TCL中环", cost_price=8.20, current_shares=6200, sellable_shares=6200, buy_date="2026-12-23")
    pl = eng.get_mini_chart_payload("002129", max_days=3, pos=pos)
    assert len(pl["prices"]) == 60
    assert len(pl["v3_curve"]) == 60 and len(pl["v5_curve"]) == 60 and len(pl["v20_curve"]) == 60
    assert len(pl["day_boxes"]) == 3
    assert any(s["kind"] == "BUY_REAL" for s in pl["chart_signals"])
    assert any(s["kind"] == "SELL_S2" for s in pl["chart_signals"])


def test_follow_ui_persistence_arrow_keys_x_zoom_and_wheel(tmp_path: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication
    from ats.ui.follow_strategy_manager_dialog import FollowStrategyManagerDialog

    app = QApplication.instance() or QApplication([])
    layout_p = tmp_path / "follow_layout.json"
    reg = StrategyRegistry(profiles_path=tmp_path / "profiles.json")
    reg.register(VWAPMultiDayStructureStrategy())
    mgr = FollowPositionManager(state_path=tmp_path / "pos.json", audit_log_path=tmp_path / "audit.jsonl")
    mgr.upsert_position(code="002129", name="TCL中环", cost_price=8.20, shares=6200, buy_date="2026-12-21", today_str="2026-12-25")
    mgr.upsert_position(code="688525", name="佰维存储", cost_price=132.17, shares=4067, buy_date="2026-12-24", today_str="2026-12-25")

    eng = IncrementalVWAPFeatureEngine()
    base_ts = 1797816600.0
    for c, base_px in (("002129", 8.0), ("688525", 131.0)):
        bars = [
            IntradayBar(
                ts=base_ts + i * 60, date="2026-12-25",
                hhmm=f"{9 + (30 + i) // 60:02d}:{(30 + i) % 60:02d}",
                open=base_px, high=base_px + 0.1, low=base_px - 0.1, close=base_px + (i % 5) * 0.02,
                volume=10000.0, amount=base_px * 10000.0,
            )
            for i in range(120)
        ]
        eng.seed_multiday_bars(c, bars, trade_date="2026-12-25")

    feed = RamdiskTdxDataFeed(
        daily_loader=lambda code, dl, full: pd.DataFrame({
            "date": ["2026-12-23", "2026-12-24", "2026-12-25"],
            "open": [8.0, 7.8, 7.6], "high": [8.1, 7.9, 7.7], "low": [7.9, 7.5, 7.4], "close": [7.9, 7.6, 7.43],
            "vol": [1e6, 1.2e6, 1.1e6], "amount": [7.9e6, 9.1e6, 8.2e6],
        }),
        quote_fetcher=lambda codes: [
            {"code": c, "name": c, "trade_date": "2026-12-25", "hhmm_int": 1430,
             "price": 7.43 if c == "002129" else 130.37, "open": 7.6, "high": 7.7, "low": 7.4,
             "last_close": 7.6, "vol": 1_000_000.0, "amount": 7.54e6 if c == "002129" else 1.30e8}
            for c in codes
        ],
    )

    dlg = FollowStrategyManagerDialog(
        feed=feed, pos_manager=mgr, registry=reg, feature_engine=eng,
        auto_start_timer=False, layout_config_path=layout_p,
    )
    dlg._seeded_codes.update(("002129", "688525"))
    dlg._run_cycle_worker()
    app.processEvents()
    assert dlg.model.rowCount() == 2
    assert dlg.table.wordWrap() is False

    # 1. 上下键切换与联动信号
    linked = []
    dlg.code_selected.connect(lambda c, n: linked.append((c, n)))
    dlg.table.selectRow(0)
    app.processEvents()
    dlg.table.selectRow(1)
    app.processEvents()
    assert linked and linked[-1][0] == "688525"
    assert dlg._selected_code == "688525"

    # 2. 滚轮放大缩小视口
    mc = dlg.mini_chart
    mc.resize(800, 300)
    mc.grab()
    total_n = len(mc._payload["prices"])
    assert total_n == 120
    mc.zoom_by(120, anchor_ratio=0.8)
    vis_in = mc._view_end - mc._view_start
    assert 24 <= vis_in < total_n
    mc.grab()
    mc.zoom_by(-120, anchor_ratio=0.8)
    assert (mc._view_end - mc._view_start) > vis_in
    mc.reset_zoom()
    assert (mc._view_end - mc._view_start) == total_n

    # 3. X 键全窗放大、放大态 Key_Up 翻股、Esc 还原
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_X, Qt.KeyboardModifier.NoModifier))
    app.processEvents()
    assert dlg._chart_maximized is True
    assert dlg.v_split.sizes()[0] == 0
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier))
    app.processEvents()
    assert dlg._selected_code == "002129"
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    app.processEvents()
    assert dlg._chart_maximized is False

    # 4. 列宽与周期持久化恢复
    dlg.table.setColumnWidth(7, 222)
    dlg._set_chart_days(3)
    dlg._save_layout()
    dlg.close()

    dlg2 = FollowStrategyManagerDialog(
        feed=feed, pos_manager=mgr, registry=reg, feature_engine=eng,
        auto_start_timer=False, layout_config_path=layout_p,
    )
    assert dlg2.table.columnWidth(7) == 222
    assert dlg2._chart_days == 3
    dlg2.close()


def test_daily_kline_payload_and_10d_20d_modes(tmp_path: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ats.ui.follow_strategy_manager_dialog import FollowStrategyManagerDialog

    app = QApplication.instance() or QApplication([])
    dates = pd.date_range("2026-08-01", periods=60, freq="B").strftime("%Y-%m-%d").tolist()
    df_day = pd.DataFrame({
        "date": dates,
        "open": np.linspace(10.0, 13.0, 60),
        "high": np.linspace(10.3, 13.4, 60),
        "low": np.linspace(9.8, 12.8, 60),
        "close": np.linspace(10.1, 13.2, 60),
        "vol": np.full(60, 1_000_000.0),
        "amount": np.linspace(10.1, 13.2, 60) * 1_000_000.0,
        "td_buy": [0] * 59 + [8],
        "td_sell": [0] * 50 + [8] + [0] * 9,
        "ratio1": np.full(60, 2.5),
        "ch_upper": np.linspace(10.5, 13.8, 60),
        "ch_lower": np.linspace(9.5, 12.5, 60),
    })

    feed = RamdiskTdxDataFeed(daily_loader=lambda c, dl, full: df_day)
    pos = FollowPositionState(code="002384", name="东山精密", cost_price=11.5, current_shares=1000, sellable_shares=1000, buy_date=dates[30])
    pl = feed.load_daily_kline_payload("002384", dl=60, pos=pos)
    assert pl["chart_mode"] == "day"
    assert len(pl["prices"]) == 60
    assert len(pl["v5_curve"]) == 60 and len(pl["v20_curve"]) == 60
    assert len(pl["obvs"]) == 60 and len(pl["maobvs"]) == 60
    assert any(s["kind"] == "BUY_REAL" for s in pl["chart_signals"])
    assert any(s["label"] == "卖8" for s in pl["chart_signals"])

    # 验证日线模式离屏渲染及最小 15 根滚轮缩放
    layout_p = tmp_path / "layout_day.json"
    reg = StrategyRegistry(profiles_path=tmp_path / "profiles.json")
    reg.register(VWAPMultiDayStructureStrategy())
    mgr = FollowPositionManager(state_path=tmp_path / "pos.json", audit_log_path=tmp_path / "audit.jsonl")
    dlg = FollowStrategyManagerDialog(
        feed=feed, pos_manager=mgr, registry=reg,
        auto_start_timer=False, layout_config_path=layout_p,
    )
    assert set(("1d", "3d", "5d", "10d", "20d", "day")).issubset(dlg._mode_btns.keys())
    dlg.mini_chart.resize(800, 320)
    dlg.mini_chart.set_payload(pl, cost_price=11.5, inval_price=11.0)
    dlg.mini_chart.grab()
    for _ in range(12):
        dlg.mini_chart.zoom_by(120)
    assert (dlg.mini_chart._view_end - dlg.mini_chart._view_start) == 15
    dlg.mini_chart.reset_zoom()
    assert (dlg.mini_chart._view_end - dlg.mini_chart._view_start) == 60

    # 持久化 chart_mode="20d" / "day"
    dlg._set_chart_mode("20d")
    dlg._save_layout()
    dlg.close()

    dlg2 = FollowStrategyManagerDialog(
        feed=feed, pos_manager=mgr, registry=reg,
        auto_start_timer=False, layout_config_path=layout_p,
    )
    assert dlg2._chart_mode == "20d"
    assert dlg2._chart_days == 20
    dlg2.close()
    feed.close()


def test_sbc_ad_period_rotation_and_magnetic_dock(tmp_path: Path):
    import json
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import QEvent, QRect, Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QApplication
    from ats.ui.follow_strategy_manager_dialog import (
        FollowStrategyManagerDialog,
        _format_follow_dock_window_title,
    )

    app = QApplication.instance() or QApplication([])
    layout_p = tmp_path / "follow_dock.json"
    reg = StrategyRegistry(profiles_path=tmp_path / "profiles.json")
    reg.register(VWAPMultiDayStructureStrategy())
    mgr = FollowPositionManager(state_path=tmp_path / "pos.json", audit_log_path=tmp_path / "audit.jsonl")
    feed = RamdiskTdxDataFeed(
        daily_loader=lambda c, dl, full: pd.DataFrame(),
        quote_fetcher=lambda codes: [],
    )
    dlg = FollowStrategyManagerDialog(
        feed=feed, pos_manager=mgr, registry=reg,
        auto_start_timer=False, layout_config_path=layout_p,
    )
    assert dlg._magnetic_dock is not None
    assert dlg._chart_mode == "5d"

    # A/D 对齐 SBC 周期切换（双向循环）
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_D, Qt.KeyboardModifier.NoModifier))
    assert dlg._chart_mode == "10d"
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_D, Qt.KeyboardModifier.NoModifier))
    assert dlg._chart_mode == "20d"
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_D, Qt.KeyboardModifier.NoModifier))
    assert dlg._chart_mode == "day"
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_D, Qt.KeyboardModifier.NoModifier))
    assert dlg._chart_mode == "1d"
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier))
    assert dlg._chart_mode == "day"
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier))
    assert dlg._chart_mode == "20d"

    # Ctrl+A / Ctrl+D 不触发周期切换
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier))
    assert dlg._chart_mode == "20d"

    # T 键置顶自动暂存并退出贴边，取消置顶恢复 _top_restore_dock
    dlg.anchor_edge = "right"
    dlg.normal_geometry = QRect(600, 100, 720, 460)
    dlg.is_hidden_state = False
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_T, Qt.KeyboardModifier.NoModifier))
    assert dlg.stays_on_top is True
    assert dlg.anchor_edge is None
    assert dlg._top_restore_dock is not None
    dlg.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_T, Qt.KeyboardModifier.NoModifier))
    assert dlg.stays_on_top is False
    assert dlg._top_restore_dock is None
    assert dlg.anchor_edge == "right"

    # 磁吸状态持久化
    dlg.anchor_edge = "right"
    dlg.is_hidden_state = True
    dlg._save_layout(sync=True)
    saved = json.loads(layout_p.read_text(encoding="utf-8"))
    assert saved["anchor_edge"] == "right"
    assert saved["is_hidden_state"] is True
    assert "geometry" in saved and len(saved["geometry"]) == 4

    # 动态把手标题格式
    dlg._apply_cycle_payload({"rows": [], "p0": 2, "p1": 1, "buy": 3, "perf": {}})
    assert dlg.windowTitle() == _format_follow_dock_window_title(0, 2, 1, 3)
    assert "清2" in dlg.windowTitle() and "减1" in dlg.windowTitle() and "买3" in dlg.windowTitle()

    # 周期按钮高亮属性与选中态互斥检查
    for k, btn in dlg._mode_btns.items():
        assert btn.property("periodBtn") is True
        assert btn.isChecked() is (k == dlg._chart_mode)

    # 周期切换必须重置缩放视口，避免从短周期切长周期卡在 2/290 放大态
    mc = dlg.mini_chart
    mc.set_payload({"code": "002129", "prices": [7.5, 7.6], "days_count": 1}, period_key="1d")
    assert mc._view_start == 0 and mc._view_end == 2
    assert mc._period_label == "当日"
    mc.set_payload({"code": "002129", "prices": [7.5 + i * 0.01 for i in range(120)], "days_count": 5}, period_key="5d")
    assert mc._view_start == 0 and mc._view_end == 120
    assert mc._period_label == "5日"
    # 同周期全视口下新增 bar 自动展开到全量
    mc.set_payload({"code": "002129", "prices": [7.5 + i * 0.01 for i in range(125)], "days_count": 5}, period_key="5d")
    assert mc._view_start == 0 and mc._view_end == 125
    # 同周期用户主动放大后新增 bar 保持缩放宽度
    mc.zoom_by(120)
    zoomed_vis = mc._view_end - mc._view_start
    assert zoomed_vis < 125
    mc.set_payload({"code": "002129", "prices": [7.5 + i * 0.01 for i in range(128)], "days_count": 5}, period_key="5d")
    assert (mc._view_end - mc._view_start) == zoomed_vis
    # 切换到日线再切回 5 日均自动重置为全视口
    mc.set_payload({"code": "002129", "chart_mode": "day", "prices": [7.5 + i * 0.02 for i in range(60)]}, period_key="day")
    assert mc._view_start == 0 and mc._view_end == 60
    assert mc._period_label == "日线"
    mc.set_payload({"code": "002129", "prices": [7.5 + i * 0.01 for i in range(128)], "days_count": 5}, period_key="5d")
    assert mc._view_start == 0 and mc._view_end == 128

    dlg.close()
    feed.close()


def test_auto_follow_ats_startup_persistence_follow_and_command_center(tmp_path: Path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.delenv("ATS_IS_CLOSING", raising=False)
    from PyQt6.QtWidgets import QApplication
    from ats.ui.command_center_dialog import (
        CommandCenterDialog,
        should_auto_open_command_center,
    )
    from ats.ui.follow_strategy_manager_dialog import (
        FollowStrategyManagerDialog,
        should_auto_open_follow_strategy,
    )

    app = QApplication.instance() or QApplication([])

    # --- 1. FollowStrategyManagerDialog ---
    f_layout = tmp_path / "follow_auto.json"
    assert should_auto_open_follow_strategy(f_layout) is False
    reg = StrategyRegistry(profiles_path=tmp_path / "profiles.json")
    reg.register(VWAPMultiDayStructureStrategy())
    mgr = FollowPositionManager(state_path=tmp_path / "pos.json", audit_log_path=tmp_path / "audit.jsonl")
    feed = RamdiskTdxDataFeed(daily_loader=lambda c, dl, full: pd.DataFrame(), quote_fetcher=lambda codes: [])

    class _FakeParent:
        def __init__(self):
            self._is_closing = False
            self._is_exiting = False

    parent = _FakeParent()
    fdlg = FollowStrategyManagerDialog(
        parent=parent, feed=feed, pos_manager=mgr, registry=reg,
        auto_start_timer=False, layout_config_path=f_layout,
    )
    fdlg.show()
    app.processEvents()
    assert should_auto_open_follow_strategy(f_layout) is True

    # 用户主动关闭 -> 下次不随 ATS 启动
    fdlg.close()
    app.processEvents()
    assert should_auto_open_follow_strategy(f_layout) is False

    # 重新打开 -> 恢复 is_open=True；模拟 ATS 退出 -> 保留 is_open=True
    fdlg.show()
    app.processEvents()
    assert should_auto_open_follow_strategy(f_layout) is True
    fdlg._closing_with_ats = True
    fdlg.close()
    app.processEvents()
    assert should_auto_open_follow_strategy(f_layout) is True

    # 磁吸隐藏态随 ATS 退出 -> 同样保留 is_open=True
    fdlg2 = FollowStrategyManagerDialog(
        parent=parent, feed=RamdiskTdxDataFeed(daily_loader=lambda c, dl, full: pd.DataFrame(), quote_fetcher=lambda codes: []),
        pos_manager=mgr, registry=reg, auto_start_timer=False, layout_config_path=f_layout,
    )
    fdlg2.show()
    app.processEvents()
    fdlg2.anchor_edge = "right"
    fdlg2.is_hidden_state = True
    fdlg2.hide()
    parent._is_closing = True
    fdlg2.close()
    app.processEvents()
    assert should_auto_open_follow_strategy(f_layout) is True
    parent._is_closing = False

    # --- 2. CommandCenterDialog (作战台) ---
    cc_layout = tmp_path / "cc_auto.json"
    assert should_auto_open_command_center(cc_layout) is False
    empty_min = tmp_path / "empty_min.pkl"
    empty_min.write_bytes(b"")
    from ats.market_regime_and_trap_evaluator import MarketRegimeTrapEvaluator
    from ats.unified_signal_ledger import UnifiedSignalLedger
    cc_ev = MarketRegimeTrapEvaluator(
        root_dir=tmp_path,
        market_pulse_db=tmp_path / "mp.db",
        minute_cache_path=empty_min,
    )
    cc_ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")

    cc_dlg = CommandCenterDialog(
        parent=parent,
        root_dir=tmp_path,
        minute_cache_path=empty_min,
        manual_holdings_path=tmp_path / "manual_h.json",
        layout_config_path=cc_layout,
        evaluator=cc_ev,
        ledger=cc_ledger,
        auto_start_timer=False,
    )
    cc_dlg.show()
    app.processEvents()
    from ats.ui.styles import flush_config_writer
    flush_config_writer(timeout_sec=1.0)
    assert should_auto_open_command_center(cc_layout) is True

    # 用户主动关闭作战台 -> 下次不随 ATS 启动
    cc_dlg.close()
    app.processEvents()
    assert should_auto_open_command_center(cc_layout) is False

    # 重新打开并在 ATS 退出时关闭 -> 保留 is_open=True
    cc_dlg.show()
    app.processEvents()
    flush_config_writer(timeout_sec=1.0)
    assert should_auto_open_command_center(cc_layout) is True
    cc_dlg._closing_with_ats = True
    cc_dlg.close()
    app.processEvents()
    assert should_auto_open_command_center(cc_layout) is True

    # 磁吸隐藏态随 ATS 退出 -> 保留 is_open=True
    cc_dlg2 = CommandCenterDialog(
        parent=parent,
        root_dir=tmp_path,
        minute_cache_path=empty_min,
        manual_holdings_path=tmp_path / "manual_h.json",
        layout_config_path=cc_layout,
        evaluator=cc_ev,
        ledger=cc_ledger,
        auto_start_timer=False,
    )
    cc_dlg2.show()
    app.processEvents()
    cc_dlg2.anchor_edge = "left"
    cc_dlg2.is_hidden_state = True
    cc_dlg2.hide()
    parent._is_closing = True
    cc_dlg2.close()
    app.processEvents()
    assert should_auto_open_command_center(cc_layout) is True
    for w in (fdlg, fdlg2, cc_dlg, cc_dlg2):
        w.deleteLater()
    app.processEvents()
    feed.close()


def test_tdx_intraday_index_time_parsing_20d_preserves_today_and_no_afterhours_bar():
    # 1. 模拟真实 TDX fetch_intraday_bars schema：HH:MM 在 df.index(name='time') 中，不在列里
    hhmms = []
    for m in range(120):
        hhmms.append(f"{9 + (31 + m) // 60:02d}:{(31 + m) % 60:02d}")
    for m in range(120):
        hhmms.append(f"{13 + (1 + m) // 60:02d}:{(1 + m) % 60:02d}")
    df_1d = pd.DataFrame(
        {
            "open": np.full(240, 131.0),
            "high": np.full(240, 132.0),
            "low": np.full(240, 130.0),
            "close": np.linspace(131.0, 130.37, 240),
            "bar_vol": np.full(240, 10000.0),
            "bar_amt": np.full(240, 1310000.0),
            "vwap": np.full(240, 130.5),
        },
        index=pd.Index(hhmms, name="time"),
    )
    df_1d.attrs["trade_date"] = "2026-12-25"

    # 2. 模拟真实 TDX fetch_multi_day_intraday_bars(days=20)：截止昨日 2026-12-24，不含今日 2026-12-25
    md_dates = pd.date_range("2026-11-30", periods=19, freq="B").strftime("%Y-%m-%d").tolist()
    md_rows = []
    for ds in md_dates:
        for hm in hhmms[:48]:
            md_rows.append({
                "date": ds, "time_only": hm,
                "open": 132.0, "high": 133.0, "low": 131.0, "close": 132.1,
                "bar_vol": 20000.0, "bar_amt": 2642000.0, "vwap": 132.0,
            })
    df_20d = pd.DataFrame(md_rows)

    feed = RamdiskTdxDataFeed(
        intraday_fetcher=lambda c: df_1d,
        multiday_fetcher=lambda c, d: df_20d,
    )
    td_bars = feed.fetch_today_minute_bars("688525")
    assert len(td_bars) == 240
    assert td_bars[0].date == "2026-12-25" and td_bars[0].hhmm == "09:31"
    assert td_bars[-1].date == "2026-12-25" and td_bars[-1].hhmm == "15:00"
    assert all(b.hhmm != "00:00" for b in td_bars)

    # fetch_multiday_intraday_from_tdx(days=20) 必须自动补齐今日 2026-12-25 的 240 根明细
    md_bars = feed.fetch_multiday_intraday_from_tdx("688525", days=20)
    assert any(b.date == "2026-12-25" for b in md_bars)
    assert sum(1 for b in md_bars if b.date == "2026-12-25") == 240

    # seed_multiday_bars 收到缺失今日的稀疏多日包时绝不清空已有的今日 240 根分时
    eng = IncrementalVWAPFeatureEngine()
    eng.seed_multiday_bars("688525", td_bars, trade_date="2026-12-25")
    sparse_yesterday = [b for b in md_bars if b.date < "2026-12-25"]
    eng.seed_multiday_bars("688525", sparse_yesterday)
    pl_1d = eng.get_mini_chart_payload("688525", max_days=1)
    assert len(pl_1d["prices"]) == 240
    assert pl_1d["dates"][0] == "2026-12-25"
    assert pl_1d["hhmms"][0] == "09:31" and pl_1d["hhmms"][-1] == "15:00"

    # 盘后 22:05 轮询 quote 绝不能往 today_bars 追加假柱
    eng.update_quote({
        "code": "688525", "name": "佰维存储",
        "trade_date": "2026-12-25", "hhmm_int": 2205,
        "price": 130.37, "open": 131.0, "high": 132.99, "low": 127.80,
        "prev_close": 132.22, "vol_shares": 9_483_200.0, "amount_yuan": 1_237_188_992.0,
        "vwap": 130.46,
    })
    pl_after = eng.get_mini_chart_payload("688525", max_days=1)
    assert len(pl_after["prices"]) == 240
    assert pl_after["hhmms"][-1] == "15:00"
    assert "22:05" not in pl_after["hhmms"]
    feed.close()


def test_pendulum_escape_daily_gate_wave_fsm_and_strong_pullback_shield():
    from ats.execution_follow.pendulum_escape import (
        detect_pendulum_escape_bar,
        is_strong_uptrend_pullback_shield,
        simulate_vwap_wave_signals,
    )

    # 1. 强势突破洗盘盾（002645 12-25 10:29 封板前洗盘形态）必须开启护盾
    assert is_strong_uptrend_pullback_shield(
        price=12.94, vw=12.90, v3=12.45, prev_close=12.31,
        vw_slope_pct=0.05, obv=500000.0, maobv=300000.0,
    ) is True
    # 弱势破位/OBV走弱绝不开启护盾
    assert is_strong_uptrend_pullback_shield(
        price=12.94, vw=12.90, v3=12.45, prev_close=12.31,
        vw_slope_pct=-0.03, obv=200000.0, maobv=300000.0,
    ) is False

    # 2. 日线总闸门一票否决高位追涨 (td_sell >= 7 或 bias20_prev > 7.5)
    assert detect_pendulum_escape_bar(
        price=12.31, day_high=12.53, day_low=11.66, vw=12.14, v3=12.22, v5=12.19,
        vw_slope_pct=0.02, obv=1000.0, maobv=800.0, hhmm="14:40", vol_ratio=1.65,
        d_info={"td_sell": 8, "bias20_prev_pct": 1.0, "ma_spread_pct": 1.0, "ma20_slope_5d_pct": -0.6},
    ) is None

    # 3. 002645 2026-12-24 黄金坑钟摆逃逸精准捕获
    esc = detect_pendulum_escape_bar(
        price=12.31, day_high=12.53, day_low=11.66, vw=12.14, v3=12.22, v5=12.19,
        vw_slope_pct=0.02, obv=1000.0, maobv=800.0, hhmm="14:40", vol_ratio=1.65,
        d_info={
            "ma5_prev": 12.14, "ma10_prev": 12.18, "ma20_prev": 12.27,
            "ma_spread_pct": 1.04, "ma20_slope_5d_pct": -0.64, "bias20_prev_pct": -1.39,
            "td_sell": 1, "td_buy": 0, "zone": "MID_TREND",
        },
    )
    assert esc is not None and esc["escape_type"] == "E1_SHAKEOUT"

    # 4. 002384 2026-12-15 低位反包逃逸精准捕获
    esc3 = detect_pendulum_escape_bar(
        price=74.11, day_high=74.60, day_low=71.01, vw=72.90, v3=73.40, v5=73.80,
        vw_slope_pct=0.03, obv=1200.0, maobv=900.0, hhmm="14:45", vol_ratio=1.1,
        d_info={
            "ma5_prev": 74.5, "ma10_prev": 76.0, "ma20_prev": 79.1,
            "ma_spread_pct": 5.8, "ma20_slope_5d_pct": -4.6, "bias20_prev_pct": -6.34,
            "td_sell": 1, "td_buy": 2, "zone": "LOW_REVERSAL",
        },
    )
    assert esc3 is not None and esc3["escape_type"] == "E3_BOTTOM_SNAP"

    # 5. 波段状态机：FLAT 期绝不发射卖点/受阻点；12-24 逃逸买入，12-25 强势洗盘不误报 [阻]/[减1/2]
    merged = []
    vwaps, v3c, v5c, v20c, obvs, maobvs = [], [], [], [], [], []
    base_ts = 1797816600.0
    # Day 1 (12-23): 下跌/弱势（FLAT 状态不应出现任何 [阻]/[减1/2]/[清仓]）
    for m in range(20):
        px = 12.10 - m * 0.01
        merged.append(IntradayBar(ts=base_ts + m * 60, date="2026-12-23", hhmm=f"{13 + m // 60:02d}:{m % 60:02d}", open=px, high=px + 0.05, low=px - 0.05, close=px, volume=10000.0, amount=px * 10000.0))
        vwaps.append(12.25); v3c.append(12.22); v5c.append(12.20); v20c.append(12.26)
        obvs.append(100.0); maobvs.append(200.0)
    # Day 2 (12-24): 早盘砸坑 11.66，尾盘 14:40 拉起收复 12.31
    for m in range(20):
        hh = 14
        mm = 25 + m
        lo = 11.66 if m == 0 else 12.25
        px = 11.80 if m == 0 else 12.31
        merged.append(IntradayBar(ts=base_ts + 86400 + m * 60, date="2026-12-24", hhmm=f"{hh:02d}:{mm:02d}", open=12.19, high=12.40, low=lo, close=px, volume=50000.0, amount=px * 50000.0))
        vwaps.append(12.14); v3c.append(12.22); v5c.append(12.19); v20c.append(12.25)
        obvs.append(500.0); maobvs.append(300.0)
    # Day 3 (12-25): 大涨强势洗盘（VW 上倾、OBV>MAOBV、远在 3V 上方），小回踩绝不误报 [阻]/[减1/2]
    for m in range(20):
        vw_i = 12.80 + m * 0.02
        px = vw_i - 0.04 if m in (8, 9, 12, 13) else vw_i + 0.15
        merged.append(IntradayBar(ts=base_ts + 172800 + m * 60, date="2026-12-25", hhmm=f"10:{10 + m:02d}", open=12.40, high=vw_i + 0.2, low=12.40, close=px, volume=40000.0, amount=px * 40000.0))
        vwaps.append(vw_i); v3c.append(12.45); v5c.append(12.40); v20c.append(12.38)
        obvs.append(900.0); maobvs.append(500.0)

    daily = DailyContext(
        code="002645", is_valid=True,
        daily_positioning_by_date={
            "2026-12-23": {"ma5_prev": 12.16, "ma10_prev": 12.18, "ma20_prev": 12.28, "ma_spread_pct": 1.06, "ma20_slope_5d_pct": -0.65, "bias20_prev_pct": 0.2, "prev_close": 12.32, "avg_vol_5d": 100000.0, "td_sell": 0, "td_buy": 0, "zone": "MID_TREND"},
            "2026-12-24": {"ma5_prev": 12.14, "ma10_prev": 12.18, "ma20_prev": 12.27, "ma_spread_pct": 1.04, "ma20_slope_5d_pct": -0.64, "bias20_prev_pct": -1.39, "prev_close": 12.10, "avg_vol_5d": 100000.0, "td_sell": 1, "td_buy": 0, "zone": "MID_TREND"},
            "2026-12-25": {"ma5_prev": 12.18, "ma10_prev": 12.18, "ma20_prev": 12.27, "ma_spread_pct": 0.78, "ma20_slope_5d_pct": -0.43, "bias20_prev_pct": 0.30, "prev_close": 12.31, "avg_vol_5d": 100000.0, "td_sell": 2, "td_buy": 0, "zone": "MID_TREND"},
        },
    )
    sigs, _arrows, evs, summary = simulate_vwap_wave_signals(
        merged, vwaps, v3c, v5c, v20c, obvs, maobvs, daily=daily, code="002645",
    )
    assert len(evs) == 1 and evs[0]["entry_date"] == "2026-12-24"
    assert not any(s["kind"] in ("REJECT", "SELL_S1", "SELL_S2") for s in sigs)
    assert summary["count"] == 1


def test_add_follow_position_dialog_defaults_0_and_100():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ats.ui.follow_strategy_manager_dialog import AddFollowPositionDialog

    app = QApplication.instance() or QApplication([])
    dlg = AddFollowPositionDialog()
    # 默认 0 股观察，仅输代码即可直接提交
    assert dlg.spin_shares.value() == 0
    assert dlg.spin_cost.isEnabled() is False
    dlg.ed_code.setText("002645")
    assert dlg.get_values() == ("002645", 0, 0.0, "")

    # 一键 100 股试仓
    dlg.btn_preset_100.click()
    app.processEvents()
    assert dlg.spin_shares.value() == 100
    assert dlg.spin_cost.isEnabled() is True

    # 支持简写 "002645 100 12.31"
    dlg.btn_preset_0.click()
    dlg.ed_code.setText("002645 100 12.31")
    c6, sh, cost, bdate = dlg.get_values()
    assert c6 == "002645" and sh == 100 and cost == pytest.approx(12.31) and len(bdate) == 10
    dlg.deleteLater()
    app.processEvents()


def test_wave_reentry_prewindow_holding_high_shield_and_weekend_date():
    import datetime
    from ats.execution_follow.pendulum_escape import (
        is_strong_uptrend_pullback_shield,
        simulate_vwap_wave_signals,
    )
    from ats.execution_follow.ramdisk_tdx_feed import _resolve_active_trade_date

    # 1. 高位强板横盘洗盘盾（002645 12-25 10:10~10:20 均价斜率暂平仍受保护）
    assert is_strong_uptrend_pullback_shield(
        price=12.95, vw=12.99, v3=12.45, prev_close=12.31,
        vw_slope_pct=0.0, obv=500000.0, maobv=300000.0,
    ) is True

    # 2. 周六 2026-12-26 01:20 必须回退到最近交易日 2026-12-25
    sat_dt = datetime.datetime(2026, 12, 26, 1, 20)
    assert _resolve_active_trade_date(sat_dt) == "2026-12-25"

    # 3. 买入日早于视口首日 (600150 风格)：初始即入 LONG_T1 管理，破位清仓后仍能捕获后续新波段
    merged = []
    vwaps, v3c, v5c, v20c, obvs, maobvs = [], [], [], [], [], []
    base_ts = 1796088600.0
    # Day 1 (12-01): 跌破 VW+3V+OBV 触发清仓
    for m in range(10):
        px = 35.0 - m * 0.05
        merged.append(IntradayBar(ts=base_ts + m * 60, date="2026-12-01", hhmm=f"10:{m:02d}", open=px, high=px + 0.02, low=px - 0.02, close=px, volume=10000.0, amount=px * 10000.0))
        vwaps.append(35.3); v3c.append(35.2); v5c.append(35.2); v20c.append(35.1)
        obvs.append(100.0); maobvs.append(300.0)
    # Day 2 (12-02): 冷静期
    for m in range(5):
        px = 35.0
        merged.append(IntradayBar(ts=base_ts + 86400 + m * 60, date="2026-12-02", hhmm=f"10:{m:02d}", open=px, high=px + 0.02, low=px - 0.02, close=px, volume=10000.0, amount=px * 10000.0))
        vwaps.append(35.0); v3c.append(35.0); v5c.append(35.0); v20c.append(35.0)
        obvs.append(100.0); maobvs.append(200.0)
    # Day 3 (12-03): 黄金坑拉回逃逸 (pos.buy_date 在视口之前，不再永久死锁)
    for m in range(10):
        lo = 34.0 if m == 0 else 35.0
        px = 34.3 if m == 0 else 35.4
        merged.append(IntradayBar(ts=base_ts + 172800 + m * 60, date="2026-12-03", hhmm=f"14:{25 + m:02d}", open=35.0, high=35.5, low=lo, close=px, volume=30000.0, amount=px * 30000.0))
        vwaps.append(35.1); v3c.append(35.1); v5c.append(35.1); v20c.append(35.0)
        obvs.append(500.0); maobvs.append(200.0)

    pos_pre = FollowPositionState(
        code="600150", name="中国船舶", cost_price=34.25,
        current_shares=100, sellable_shares=100, buy_date="2026-11-20",
    )
    daily_pre = DailyContext(
        code="600150", is_valid=True,
        daily_positioning_by_date={
            "2026-12-03": {"ma5_prev": 35.0, "ma10_prev": 35.0, "ma20_prev": 34.9, "ma_spread_pct": 1.0, "ma20_slope_5d_pct": 0.2, "bias20_prev_pct": 0.3, "prev_close": 35.0, "avg_vol_5d": 100000.0, "td_sell": 0, "td_buy": 0, "zone": "MID_TREND"},
        },
    )
    sigs_pre, _, evs_pre, _ = simulate_vwap_wave_signals(
        merged, vwaps, v3c, v5c, v20c, obvs, maobvs, daily=daily_pre, pos=pos_pre, code="600150",
    )
    assert any(s["kind"] == "SELL_S2" for s in sigs_pre)
    assert len(evs_pre) == 1 and evs_pre[0]["entry_date"] == "2026-12-03"

    # 4. 买入日在视口内 (300619 风格)：清仓返回 FLAT 后，后续日期逃逸买点必须正常触发
    pos_in = FollowPositionState(
        code="300619", name="金银河", cost_price=35.5,
        current_shares=100, sellable_shares=100, buy_date="2026-11-30",
    )
    merged_in = [IntradayBar(ts=base_ts - 86400, date="2026-11-30", hhmm="14:55", open=35.5, high=35.6, low=35.4, close=35.5, volume=10000.0, amount=355000.0)] + merged
    sigs_in, _, evs_in, _ = simulate_vwap_wave_signals(
        merged_in, [35.5] + vwaps, [35.5] + v3c, [35.5] + v5c, [35.5] + v20c, [200.0] + obvs, [200.0] + maobvs,
        daily=daily_pre, pos=pos_in, code="300619",
    )
    assert any(s["kind"] == "BUY_REAL" for s in sigs_in)
    assert any(s["kind"] == "SELL_S2" for s in sigs_in)
    assert len(evs_in) == 1 and evs_in[0]["entry_date"] == "2026-12-03"


def test_vwap_strategy_v3_horse_race_shield_protects_leader_but_keeps_hard_stop():
    """M5 门禁：T+1 领跑股命中 V3 赛马护盾时屏蔽普通 S1 减半洗出，但硬止损 S3_HARD_STOP 绝对不可放宽。"""
    strat = VWAPMultiDayStructureStrategy()
    pos = FollowPositionState(
        code="002645", name="华宏科技", cost_price=12.00,
        current_shares=1000, sellable_shares=1000, buy_date="2026-12-24", days_held=1,
        phase=PHASE_HOLDING,
    )
    # 1. T+1 强势领跑回踩（未触发硬止损）：赛马护盾屏蔽普通 S1_VWAP_REJECT_EXHAUST
    feat_leader = _make_feat(
        "002645", hhmm_int=1010, price=12.50, high=12.70, vw_today=12.60, v3=12.10, v5=12.00,
        vwap_reject_count=2, lower_high_count=2, obv_below_maobv=True,
    )
    sig_no_shield = strat.evaluate_position(pos, feat_leader, now_ts=1000.0)
    assert sig_no_shield.action != ACT_HOLD  # 无护盾时触发 S1 减半

    setattr(feat_leader, "v3_rank_dp_pct", 98.3)
    sig_shield = strat.evaluate_position(pos, feat_leader, now_ts=1000.0)
    assert sig_shield.action == ACT_HOLD
    assert "赛马领跑护盾" in sig_shield.reason_cn

    # 2. 即使带赛马护盾，一旦触及硬止损线，仍必须无条件立即 S3_HARD_STOP 清仓
    feat_stop = _make_feat(
        "002645", hhmm_int=1020, price=11.40, high=12.50, vw_today=12.20, v3=12.10, v5=12.00,
    )
    setattr(feat_stop, "v3_rank_dp_pct", 98.3)
    sig_stop = strat.evaluate_position(pos, feat_stop, now_ts=1100.0)
    assert sig_stop.action == ACT_EXIT_ALL
    assert sig_stop.rule_id == "S3_HARD_STOP"








