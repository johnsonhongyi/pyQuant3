# -*- coding: utf-8 -*-
"""全市场静态日线前置矩阵与多日滚动潮汐+钟摆逃逸回测框架单测。"""

from __future__ import annotations

import datetime
import time
import warnings
from pathlib import Path

import numpy as np
import pytest

from ats.fusion.daily_position_matrix import DailyHistoryCube, DailyPositionMatrix
from ats.fusion.pendulum_pool import (
    REGIME_BREAKDOWN,
    REGIME_ESCAPE_UP,
    REGIME_WASHOUT,
    PendulumAnomalyPool,
    classify_intraday_regime_vec,
)
from ats.fusion.tide_kinetic_sequence import (
    K1_EARLY_HEAD_UP,
    K2_CHARGE_BREAK,
    K3_PULLBACK_HOLD,
    KineticSequenceTracker,
    TideEcologyHandoffTracker,
    should_apply_horse_race_shield,
)
from ats.fusion.tide_water_and_race import (
    TIDE_WAVE_DRY_EBB_TAIL,
    TIDE_WAVE_DRY_FLOOD,
    TIDE_WAVE_FLOOD_STRONG,
    TIDE_WAVE_PANIC_EBB,
    compute_compact_sector_attribution_slot,
    compute_cross_sectional_race_vec,
    compute_market_water_slot,
    get_top3_compact_sectors_for_stock,
)
from ats.fusion.tide_pendulum_backtest import (
    RollingMultiDayBacktester,
    _aggregate_group,
    _enrich_anchors_from_daily_cube,
    _simulate_forward_wave_exit,
    _work_time_ratio_from_hhmm,
    BacktestTradeRecord,
    compute_best_sector_fs_at_slot,
    evaluate_pendulum_escape_slot_vec,
)


def _make_cube(n_days: int = 25, n_codes: int = 3) -> DailyHistoryCube:
    base_d = datetime.date(2026, 11, 20)
    dates = []
    cur = base_d
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += datetime.timedelta(days=1)
    codes = tuple(f"00264{i}" for i in range(n_codes))
    base = np.full((n_days, n_codes), 12.2, dtype=np.float32)
    vol = np.full((n_days, n_codes), 1_000_000.0, dtype=np.float64)
    amt = base.astype(np.float64) * vol
    return DailyHistoryCube(dates, codes, base.copy(), base + 0.2, base - 0.2, base.copy(), vol, amt, source="synthetic")


def test_daily_cube_strict_causality_and_minute_synthesis(tmp_path: Path):
    cube = _make_cube(n_days=25, n_codes=2)
    target_d = cube.dates[-2]
    mat_orig = cube.slice_for_day(cube.codes, target_d)

    # 篡改 target_d 及之后的所有 K 线，slice_for_day(target_d) 必须逐位完全一致（零未来函数）
    cube.close[-2:] = 999.0
    cube.high[-2:] = 1099.0
    cube.low[-2:] = 899.0
    cube.vol[-2:] = 999_999_999.0
    mat_mut = cube.slice_for_day(cube.codes, target_d)

    assert mat_orig.source_last_date == mat_mut.source_last_date
    assert mat_orig.source_last_date < target_d
    assert np.array_equal(mat_orig.ma20_prev, mat_mut.ma20_prev)
    assert np.array_equal(mat_orig.hist_pv_19, mat_mut.hist_pv_19)
    assert np.array_equal(mat_orig.td_sell, mat_mut.td_sell)

    # 缺失代码切片不应产生 RuntimeWarning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        mat_missing = cube.slice_for_day(["002640", "999999"], target_d)
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert bool(mat_missing.valid_mask[0]) is True
    assert bool(mat_missing.valid_mask[1]) is False

    # npz 往返持久化
    npz_p = mat_orig.save_npz(tmp_path / "dpm.npz")
    loaded = DailyPositionMatrix.load_npz(npz_p)
    assert loaded.asof_date == target_d
    assert np.allclose(loaded.ma20_prev, mat_orig.ma20_prev)

    # 分钟缓存补合成缺失交易日
    new_dt = datetime.datetime(2026, 12, 31, 10, 0)
    dt_m = np.dtype([("time", "<i8"), ("open", "<f4"), ("high", "<f4"), ("low", "<f4"), ("close", "<f4"), ("volume", "<f4"), ("amount", "<f4")])
    arr = np.array([
        (int(new_dt.timestamp() * 1000), 12.2, 12.5, 12.1, 12.4, 50000.0, 620000.0),
        (int((new_dt + datetime.timedelta(minutes=1)).timestamp() * 1000), 12.4, 12.8, 12.3, 12.7, 60000.0, 762000.0),
    ], dtype=dt_m)
    synth = cube.append_or_synthesize_from_minute_cache({"002640": arr})
    assert synth == ["2026-12-31"]
    assert cube.dates[-1] == "2026-12-31"
    assert cube.close[-1, 0] == pytest.approx(12.7, abs=0.01)


def test_vectorized_pendulum_escape_parity_and_speed():
    n = 5580
    codes = tuple(f"{i:06d}" for i in range(n))
    dpm = DailyPositionMatrix(
        asof_date="2026-12-24", source_last_date="2026-12-23", codes=codes,
        valid_mask=np.ones(n, dtype=bool),
        ma5_prev=np.full(n, 12.14, dtype=np.float32),
        ma10_prev=np.full(n, 12.18, dtype=np.float32),
        ma20_prev=np.full(n, 12.27, dtype=np.float32),
        ma_spread_pct=np.full(n, 1.04, dtype=np.float32),
        ma20_slope_5d_pct=np.full(n, -0.64, dtype=np.float32),
        bias20_prev_pct=np.full(n, -1.39, dtype=np.float32),
        prev_close=np.full(n, 12.10, dtype=np.float32),
        prev_high=np.full(n, 12.66, dtype=np.float32),
        prev_low=np.full(n, 11.97, dtype=np.float32),
        prev_high_5d=np.full(n, 12.73, dtype=np.float32),
        prev_low_5d=np.full(n, 11.83, dtype=np.float32),
        avg_vol_5d=np.full(n, 10_000_000.0, dtype=np.float32),
        td_buy=np.zeros(n, dtype=np.uint8),
        td_sell=np.ones(n, dtype=np.uint8),
        hist_pv_2=np.full(n, 240_000_000.0, dtype=np.float64),
        hist_vol_2=np.full(n, 20_000_000.0, dtype=np.float64),
        hist_pv_4=np.full(n, 480_000_000.0, dtype=np.float64),
        hist_vol_4=np.full(n, 40_000_000.0, dtype=np.float64),
        hist_pv_19=np.full(n, 2_280_000_000.0, dtype=np.float64),
        hist_vol_19=np.full(n, 190_000_000.0, dtype=np.float64),
        entry_gate_ok=np.ones(n, dtype=bool),
        is_low_reversal=np.zeros(n, dtype=bool),
    )
    # 0号股构造 002645 12-24 黄金坑逃逸；1号股 td_sell 否决；2号股平庸无信号
    dpm.entry_gate_ok[1] = False
    px = np.full(n, 12.10, dtype=np.float32)
    px[0] = 12.31
    px[1] = 12.31
    hi = np.full(n, 12.20, dtype=np.float32)
    hi[0] = 12.53
    hi[1] = 12.53
    lo = np.full(n, 12.00, dtype=np.float32)
    lo[0] = 11.66
    lo[1] = 11.66
    vw = np.full(n, 12.14, dtype=np.float32)
    cv = np.full(n, 16_000_000.0, dtype=np.float64)
    ca = cv * 12.14
    obv = np.full(n, 500_000.0, dtype=np.float64)
    maobv = np.full(n, 300_000.0, dtype=np.float64)

    t0 = time.perf_counter()
    res = evaluate_pendulum_escape_slot_vec(
        px=px, day_high=hi, day_low=lo, vw=vw, vw_prev=vw,
        cum_vol=cv, cum_amt=ca, obv=obv, maobv=maobv,
        hhmm_int=1445, work_ratio=0.95, daily_mat=dpm,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res["escape_type"][0] == 1  # E1_SHAKEOUT
    assert res["escape_score"][0] >= 80.0
    assert res["escape_type"][1] == 0  # entry_gate_ok=False veto
    assert res["escape_type"][2] == 0
    assert elapsed_ms < 15.0, f"5580-stock vectorized eval took {elapsed_ms:.2f}ms"


def test_aggregate_group_and_export_report_utf8(tmp_path: Path):
    trades = [
        BacktestTradeRecord(
            signal_date="2026-12-24", entry_hhmm="14:55", code="002645", name="华宏科技",
            escape_type="E1_SHAKEOUT", score=91.0, entry_price=12.31, sector_name="环保",
            sector_fs=72.0, sector_fs_bucket="强主线(fs>=65)", time_bucket="尾盘(14:00~14:57)",
            vol_ratio=1.65, rebound_pct=5.6, close_pos=0.75, tide_anomaly=80.0,
            t1_open_pct=0.7, t1_high_pct=9.99, t1_close_pct=9.99, t1_mae_pct=0.7, t1_limit_up=True,
            exit_date="2026-12-25", exit_hhmm="15:00", exit_rule="HORIZON_T1",
            gross_wave_pnl_pct=9.99, net_wave_pnl_pct=9.84,
        ),
        BacktestTradeRecord(
            signal_date="2026-12-24", entry_hhmm="14:40", code="000001", name="样本二",
            escape_type="E2_COMPRESS", score=70.0, entry_price=10.0, sector_name="银行",
            sector_fs=40.0, sector_fs_bucket="非主线(fs<45)", time_bucket="尾盘(14:00~14:57)",
            vol_ratio=1.3, rebound_pct=1.2, close_pos=0.7, tide_anomaly=40.0,
            t1_open_pct=-0.5, t1_high_pct=0.2, t1_close_pct=-2.0, t1_mae_pct=-2.5, t1_limit_up=False,
            exit_date="2026-12-25", exit_hhmm="10:30", exit_rule="S2_BREAK",
            gross_wave_pnl_pct=-2.0, net_wave_pnl_pct=-2.15,
        ),
    ]
    agg = _aggregate_group(trades)
    assert agg["count"] == 2
    assert agg["win_rate_pct"] == 50.0
    assert agg["profit_factor"] == pytest.approx(9.84 / 2.15, abs=0.02)
    assert agg["t1_limit_up_rate"] == 50.0

    fake_res = {
        "generated_at": "2026-12-26 02:10:00",
        "all_days": ["2026-12-24", "2026-12-25"],
        "signal_days": ["2026-12-24"],
        "daily_source": "synthetic",
        "friction_pct": 0.15,
        "hold_max_days": 3,
        "overall": {**agg, "avg_per_day": 2.0, "avg_frame_escape_ms": 1.2, "p95_frame_escape_ms": 2.0, "elapsed_sec": 0.5},
        "by_escape_type": {"E1_SHAKEOUT": _aggregate_group(trades[:1])},
        "by_sector_fs": {"强主线(fs>=65)": _aggregate_group(trades[:1])},
        "by_time_bucket": {"尾盘(14:00~14:57)": agg},
        "by_day": {"2026-12-24": agg},
        "by_combo": {},
        "notable_cases": [],
    }
    md_p, json_p = RollingMultiDayBacktester.export_report(fake_res, out_dir=tmp_path)
    assert md_p.is_file() and json_p.is_file()
    assert not md_p.read_bytes().startswith(b"\xef\xbb\xbf")
    assert not json_p.read_bytes().startswith(b"\xef\xbb\xbf")


def test_forward_exit_respects_true_calendar_gap():
    dates = ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-21"]
    codes = ("000001",)
    op = np.array([[10.0], [10.2], [10.5], [15.0]], dtype=np.float32)
    hi = np.array([[10.1], [10.6], [10.8], [16.0]], dtype=np.float32)
    lo = np.array([[9.9], [10.1], [10.3], [14.5]], dtype=np.float32)
    cl = np.array([[10.0], [10.5], [10.7], [15.5]], dtype=np.float32)
    vol = np.full((4, 1), 1_000_000.0, dtype=np.float64)
    amt = cl.astype(np.float64) * vol
    cube = DailyHistoryCube(dates, codes, op, hi, lo, cl, vol, amt, source="gap-test")

    # 分钟缓存仅含 12-15 与 12-21（跳过 12-16/12-17 缺口）
    snap_1221 = {
        "latest": 0,
        "prices": np.array([[15.5]], dtype=np.float32),
        "raw_vol": np.array([[1000.0]], dtype=np.float32),
        "vwap_today": np.array([[15.5]], dtype=np.float32),
        "vwap_bias_stock": np.array([[0.0]], dtype=np.float32),
        "day_pct_stock": np.array([[5.0]], dtype=np.float32),
        "vwap_3d": np.array([15.0], dtype=np.float32),
    }
    t1_op, t1_hi, t1_cl, t1_mae, t1_lu, ex_d, _ex_hm, ex_rule, _g_pnl, _n_pnl = _simulate_forward_wave_exit(
        code="000001",
        entry_price=10.0,
        entry_day_idx=0,
        all_days=["2026-12-15", "2026-12-21"],
        snaps_by_day={"2026-12-15": {}, "2026-12-21": snap_1221},
        code_idx_by_day={"2026-12-15": {"000001": 0}, "2026-12-21": {"000001": 0}},
        daily_cube=cube,
        limit_pct_val=10.0,
        minutes_arr=[570],
        friction_pct=0.15,
        hold_max_days=1,
    )
    # T+1 必须取真实次交易日 12-16 的日线 (+2%/+6%/+5%/+1%)，严禁误跳 12-21 (+50%)
    assert t1_op == pytest.approx(2.0, abs=0.05)
    assert t1_hi == pytest.approx(6.0, abs=0.05)
    assert t1_cl == pytest.approx(5.0, abs=0.05)
    assert t1_mae == pytest.approx(1.0, abs=0.05)
    assert t1_lu is False
    assert ex_d == "2026-12-16"
    assert ex_rule == "HORIZON_T1"


def test_classify_intraday_regime_separates_washout_breakdown_escape():
    # 0: 破位杀跌, 1: 洗筹震荡(先砸后收), 2: 强势逃逸
    px = np.array([9.4, 10.1, 10.6], dtype=np.float32)
    vw = np.array([9.8, 10.0, 10.3], dtype=np.float32)
    v3 = np.array([9.9, 10.0, 10.2], dtype=np.float32)
    v5 = np.array([10.0, 10.1, 10.1], dtype=np.float32)
    hi = np.array([10.1, 10.3, 10.7], dtype=np.float32)
    lo = np.array([9.3, 9.7, 10.1], dtype=np.float32)
    dp = np.array([-4.0, 0.2, 3.5], dtype=np.float32)
    obv = np.array([-100.0, 200.0, 500.0], dtype=np.float64)
    maobv = np.array([0.0, 100.0, 100.0], dtype=np.float64)
    vw_slope = np.array([-0.1, 0.01, 0.05], dtype=np.float32)
    abv = np.array([0.15, 0.42, 0.80], dtype=np.float32)
    dvs = np.array([0.70, 0.45, 0.25], dtype=np.float32)
    rej = np.array([2, 0, 0], dtype=np.int32)
    am_l = np.array([9.6, 9.7, 10.1], dtype=np.float32)
    pm_l = np.array([9.3, 9.9, 10.3], dtype=np.float32)

    res = classify_intraday_regime_vec(
        px=px, vw=vw, v3=v3, v5=v5, day_high=hi, day_low=lo, day_pct=dp, mkt_med_pct=0.0,
        obv=obv, maobv=maobv, vw_slope_pct=vw_slope, abv_vw_ratio=abv, down_vol_share=dvs,
        vwap_reject_cnt=rej, am_low=am_l, pm_low=pm_l, hhmm_int=1430,
    )
    assert int(res["regime"][0]) == REGIME_BREAKDOWN
    assert int(res["regime"][1]) == REGIME_WASHOUT
    assert int(res["regime"][2]) == REGIME_ESCAPE_UP


def test_pendulum_anomaly_pool_multiday_iteration_and_breakdown_eviction():
    pool = PendulumAnomalyPool()
    codes = ("000001", "000002", "000003")
    # Day 1: 000001 压缩洗筹入池，000002 黄金坑入池，000003 破位杀跌不入池
    st1 = pool.update_day_end(
        day="2026-12-21",
        codes=codes,
        regime=np.array([REGIME_WASHOUT, REGIME_ESCAPE_UP, REGIME_BREAKDOWN], dtype=np.int8),
        raw_escape_type=np.array([0, 1, 1], dtype=np.uint8),
        raw_escape_score=np.array([0.0, 82.0, 75.0], dtype=np.float32),
        day_low=np.array([10.0, 11.5, 9.0], dtype=np.float32),
        day_close=np.array([10.2, 12.1, 9.1], dtype=np.float32),
        vol_ratio=np.array([1.6, 1.8, 2.0], dtype=np.float32),
        ma_spread_pct=np.array([2.5, 2.0, 2.0], dtype=np.float32),
        entry_gate_ok=np.array([True, True, True], dtype=bool),
        sector_fs=np.array([60.0, 72.0, 50.0], dtype=np.float32),
    )
    assert st1["added"] == 2
    assert "000001" in pool.entries and "000002" in pool.entries and "000003" not in pool.entries

    # Day 2: 000001 破位杀跌被剔除，000002 继续洗筹保留且 washout_days 递增
    st2 = pool.update_day_end(
        day="2026-12-22",
        codes=codes,
        regime=np.array([REGIME_BREAKDOWN, REGIME_WASHOUT, REGIME_BREAKDOWN], dtype=np.int8),
        raw_escape_type=np.array([0, 0, 0], dtype=np.uint8),
        raw_escape_score=np.array([0.0, 0.0, 0.0], dtype=np.float32),
        day_low=np.array([9.4, 11.8, 8.8], dtype=np.float32),
        day_close=np.array([9.5, 12.0, 8.9], dtype=np.float32),
        vol_ratio=np.array([1.8, 1.1, 1.5], dtype=np.float32),
        ma_spread_pct=np.array([3.5, 2.0, 4.0], dtype=np.float32),
        entry_gate_ok=np.array([True, True, True], dtype=bool),
        sector_fs=np.array([30.0, 70.0, 20.0], dtype=np.float32),
    )
    assert st2["evicted"] == 1
    masks = pool.get_pool_masks(codes)
    assert bool(masks["in_pool"][0]) is False
    assert bool(masks["in_pool"][1]) is True
    assert int(masks["washout_days"][1]) == 2

    # 往返序列化
    pool2 = PendulumAnomalyPool.from_dict(pool.to_dict())
    assert set(pool2.entries.keys()) == {"000002"}


def test_profit_lock_and_strong_stay_exit_modes():
    cube = _make_cube(n_days=5, n_codes=1)
    # 构造 T+1: 09:33 短暂下探 -3.6%（strict 会硬止损），随后冲高 +6.0% 再跌回 VW 下方 +4.2%
    mins = [573, 574, 600, 601, 602, 603, 604, 605]
    px = np.array([[9.64], [10.00], [10.60], [10.42], [10.40], [10.38], [10.36], [10.35]], dtype=np.float32)
    vw = np.array([[9.90], [9.95], [10.45], [10.46], [10.46], [10.46], [10.46], [10.46]], dtype=np.float32)
    snap_t1 = {
        "latest": len(mins) - 1,
        "prices": px,
        "raw_vol": np.full_like(px, 1000.0),
        "vwap_today": vw,
        "vwap_bias_stock": np.zeros_like(px),
        "day_pct_stock": (px / 10.0 - 1.0) * 100.0,
        "vwap_3d": np.array([10.0], dtype=np.float32),
    }
    common = dict(
        code="002640", entry_price=10.0, entry_day_idx=0,
        all_days=[cube.dates[0], cube.dates[1]],
        snaps_by_day={cube.dates[0]: {}, cube.dates[1]: snap_t1},
        code_idx_by_day={cube.dates[0]: {"002640": 0}, cube.dates[1]: {"002640": 0}},
        daily_cube=cube, limit_pct_val=10.0, minutes_arr=mins,
        friction_pct=0.15, hold_max_days=1,
    )
    r_strict = _simulate_forward_wave_exit(**common, exit_mode="strict")
    r_lock = _simulate_forward_wave_exit(**common, exit_mode="profit_lock")
    assert r_strict[7] == "S3_HARD_STOP"
    assert r_strict[9] < 0.0
    assert r_lock[7] == "S1_PROFIT_LOCK"
    assert r_lock[9] > 3.5

    # strong_stay: T+1 尾盘 14:40 弱于 VW 且浮盈 < +0.5% -> S2_WEAK_EOD
    mins_w = [600, 880]
    px_w = np.array([[10.02], [9.95]], dtype=np.float32)
    vw_w = np.array([[10.00], [10.00]], dtype=np.float32)
    snap_w = {
        "latest": 1, "prices": px_w, "raw_vol": np.full_like(px_w, 1000.0),
        "vwap_today": vw_w, "vwap_bias_stock": np.zeros_like(px_w),
        "day_pct_stock": np.zeros_like(px_w), "vwap_3d": np.array([10.0], dtype=np.float32),
    }
    r_ss = _simulate_forward_wave_exit(
        code="002640", entry_price=10.0, entry_day_idx=0,
        all_days=[cube.dates[0], cube.dates[1]],
        snaps_by_day={cube.dates[0]: {}, cube.dates[1]: snap_w},
        code_idx_by_day={cube.dates[0]: {"002640": 0}, cube.dates[1]: {"002640": 0}},
        daily_cube=cube, limit_pct_val=10.0, minutes_arr=mins_w,
        friction_pct=0.15, hold_max_days=2, exit_mode="strong_stay",
    )
    assert r_ss[7] == "S2_WEAK_EOD"
    assert r_ss[6] == "14:40"


def test_prev_anchors_enrichment_from_daily_cube():
    cube = _make_cube(n_days=25, n_codes=2)
    ds = cube.dates[-1]
    members = {"002640": ("华宏科技", "环保"), "002641": ("样本二", "科技")}
    # 002640 缺锚点，002641 已有锚点
    enriched, dmat = _enrich_anchors_from_daily_cube(
        members, {"002641": {"prev_close": 11.11, "prev_high": 11.5, "prev_low": 10.9}}, cube, ds
    )
    assert dmat.source_last_date < ds
    assert enriched["002640"]["prev_close"] == pytest.approx(12.2, abs=0.01)
    assert enriched["002641"]["prev_close"] == pytest.approx(11.11, abs=0.01)


def test_t1_surge_lock_half_tp_and_breakeven_trail():
    cube = _make_cube(n_days=5, n_codes=1)
    # T+1: 09:42 冲高 +3.2% 触发 50% 机械落袋，09:43 直接回落至 +0.1% 触发剩余 50% 保本锁盈
    mins = [582, 583]
    px = np.array([[10.32], [10.01]], dtype=np.float32)
    vw = np.array([[10.15], [10.10]], dtype=np.float32)
    snap_t1 = {
        "latest": 1,
        "prices": px,
        "raw_vol": np.full_like(px, 1000.0),
        "vwap_today": vw,
        "vwap_bias_stock": np.zeros_like(px),
        "day_pct_stock": np.array([[3.2], [0.1]], dtype=np.float32),
        "vwap_3d": np.array([10.0], dtype=np.float32),
    }
    res = _simulate_forward_wave_exit(
        code="002640", entry_price=10.0, entry_day_idx=0,
        all_days=[cube.dates[0], cube.dates[1]],
        snaps_by_day={cube.dates[0]: {}, cube.dates[1]: snap_t1},
        code_idx_by_day={cube.dates[0]: {"002640": 0}, cube.dates[1]: {"002640": 0}},
        daily_cube=cube, limit_pct_val=10.0, minutes_arr=mins,
        friction_pct=0.15, hold_max_days=1, exit_mode="t1_surge_lock",
    )
    assert res[7] == "S1_BE_LOCK"
    assert res[9] == pytest.approx(0.5 * 3.2 + 0.5 * 0.1 - 0.15, abs=0.05)
    assert res[9] > 1.4


def test_pendulum_pool_cap_and_nan_dp_fallback():
    pool = PendulumAnomalyPool()
    codes = tuple(f"{i:06d}" for i in range(12))
    st = pool.update_day_end(
        day="2026-12-24",
        codes=codes,
        regime=np.full(12, REGIME_WASHOUT, dtype=np.int8),
        raw_escape_type=np.full(12, 1, dtype=np.uint8),
        raw_escape_score=np.arange(12, dtype=np.float32) + 60.0,
        day_low=np.full(12, 10.0, dtype=np.float32),
        day_close=np.full(12, 10.5, dtype=np.float32),
        vol_ratio=np.full(12, 1.8, dtype=np.float32),
        ma_spread_pct=np.full(12, 2.0, dtype=np.float32),
        entry_gate_ok=np.ones(12, dtype=bool),
        sector_fs=np.full(12, 60.0, dtype=np.float32),
        max_pool_size=5,
    )
    assert st["total"] == 5
    # 必须保留最高分 5 只（codes 7..11）
    assert set(pool.entries.keys()) == {f"{i:06d}" for i in range(7, 12)}


def test_future_poison_bit_exact_causality():
    """
    强制零未来函数门禁单测：
    暴力篡改 `cutoff_slot (2026-12-23 13:35)` 之后的全部日线与分钟 bar（价格×9.9、量额×99），
    断言截断前所有核心模块输出逐位完全一致（zero lookahead）。
    """
    import copy
    from ats.fusion.market_tide import MINUTES, TideDay, day_bounds

    n_days = 30
    n_codes = 12
    base_d = datetime.date(2026, 11, 12)
    dates = []
    cur = base_d
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += datetime.timedelta(days=1)
    cutoff_day = dates[-2]
    next_day = dates[-1]
    codes = tuple(f"0026{i:02d}" for i in range(n_codes))
    rng = np.random.default_rng(42)
    px_base = 12.0 + np.cumsum(rng.normal(0.0, 0.12, size=(n_days, n_codes)), axis=0).astype(np.float32)
    px_base = np.maximum(px_base, 5.0)
    vol_base = np.full((n_days, n_codes), 1_500_000.0, dtype=np.float64)
    amt_base = px_base.astype(np.float64) * vol_base

    cube_orig = DailyHistoryCube(
        list(dates), codes, px_base.copy(), px_base + 0.25, px_base - 0.25, px_base.copy(),
        vol_base.copy(), amt_base.copy(), source="poison-orig",
    )
    cube_pois = copy.deepcopy(cube_orig)
    d_pos = cube_pois.dates.index(cutoff_day)
    cube_pois.open[d_pos:] *= 9.9
    cube_pois.high[d_pos:] *= 9.9
    cube_pois.low[d_pos:] *= 0.1
    cube_pois.close[d_pos:] *= 9.9
    cube_pois.vol[d_pos:] *= 99.0
    cube_pois.amount[d_pos:] *= 99.0

    # 构造 2 日分钟缓存（每 5 分钟一根 bar，覆盖 09:30~15:00）
    dt_m = np.dtype([
        ("time", "<i8"), ("open", "<f4"), ("high", "<f4"),
        ("low", "<f4"), ("close", "<f4"), ("volume", "<f4"), ("amount", "<f4"),
    ])
    slot_indices = list(range(0, len(MINUTES), 5))
    cutoff_min = 13 * 60 + 35
    cutoff_slot = int(np.where(MINUTES == cutoff_min)[0][0])
    cutoff_ts_sec = day_bounds(cutoff_day)[0] + cutoff_min * 60 + 59

    cache_orig = {}
    cache_pois = {}
    for ci, c6 in enumerate(codes):
        rows_o = []
        rows_p = []
        for ds in (cutoff_day, next_day):
            d_start = day_bounds(ds)[0]
            for sl in slot_indices:
                m_val = int(MINUTES[sl])
                t_sec = d_start + m_val * 60
                t_ms = int(t_sec * 1000)
                p_val = float(12.0 + 0.01 * ci + 0.002 * sl)
                v_val = float(25000.0 + 100.0 * sl)
                a_val = p_val * v_val
                rows_o.append((t_ms, p_val, p_val + 0.05, p_val - 0.05, p_val, v_val, a_val))
                if t_sec > cutoff_ts_sec:
                    rows_p.append((t_ms, p_val * 9.9, p_val * 9.9, p_val * 0.1, p_val * 9.9, v_val * 99.0, a_val * 99.0))
                else:
                    rows_p.append((t_ms, p_val, p_val + 0.05, p_val - 0.05, p_val, v_val, a_val))
        cache_orig[c6] = np.array(rows_o, dtype=dt_m)
        cache_pois[c6] = np.array(rows_p, dtype=dt_m)

    members = {c6: (f"股{i}", "稀土永磁" if i < 8 else "新能源汽车") for i, c6 in enumerate(codes)}
    ind_map = {c6: ("有色" if i < 8 else "汽配") for i, c6 in enumerate(codes)}

    anc_o, dmat_o = _enrich_anchors_from_daily_cube(members, {}, cube_orig, cutoff_day)
    anc_p, dmat_p = _enrich_anchors_from_daily_cube(members, {}, cube_pois, cutoff_day)
    assert np.array_equal(dmat_o.ma20_prev, dmat_p.ma20_prev)
    assert np.array_equal(dmat_o.hist_pv_19, dmat_p.hist_pv_19)
    assert np.array_equal(dmat_o.entry_gate_ok, dmat_p.entry_gate_ok)
    for attr in (
        "imp_amp_pct", "plat_hi", "plat_lo", "vol_shrink_ratio",
        "red_circle_ok", "yellow_wake_flag", "trigger_break_px", "stop_px", "tp1_px",
    ):
        assert np.array_equal(getattr(dmat_o, attr), getattr(dmat_p, attr)), f"Future leak in dmat.{attr}"

    td_o = TideDay(cutoff_day, members, "unit-orig", industry_map=ind_map, prev_anchors=anc_o)
    td_o.import_cache(cache_orig)
    td_o.calculate()
    sn_o = td_o.snapshot(include_heavy=True)

    td_p = TideDay(cutoff_day, members, "unit-pois", industry_map=ind_map, prev_anchors=anc_p)
    td_p.import_cache(cache_pois)
    td_p.calculate()
    sn_p = td_p.snapshot(include_heavy=True)

    for key in ("prices", "day_pct_stock", "vwap_bias_stock", "stock_anomaly", "sector_score", "sector_tier", "sector_peers"):
        a = np.nan_to_num(sn_o[key][:cutoff_slot + 1], nan=-9999.0)
        b = np.nan_to_num(sn_p[key][:cutoff_slot + 1], nan=-9999.0)
        assert np.array_equal(a, b), f"Future leak detected in TideDay.{key}"

    for attr in ("raw_vol", "vwap_today", "raw_low"):
        a = np.nan_to_num(getattr(td_o, attr)[:cutoff_slot + 1], nan=-9999.0)
        b = np.nan_to_num(getattr(td_p, attr)[:cutoff_slot + 1], nan=-9999.0)
        assert np.array_equal(a, b), f"Future leak detected in TideDay.{attr}"

    fs_o, si_o = compute_best_sector_fs_at_slot(sn_o, cutoff_slot)
    fs_p, si_p = compute_best_sector_fs_at_slot(sn_p, cutoff_slot)
    assert np.array_equal(fs_o, fs_p)
    assert np.array_equal(si_o, si_p)

    # 向量化逃逸 & 分时方向判别 & 观察池预热逐位一致
    px_o = np.nan_to_num(sn_o["prices"][cutoff_slot], nan=0.0)
    px_p = np.nan_to_num(sn_p["prices"][cutoff_slot], nan=0.0)
    vw_o = np.nan_to_num(td_o.vwap_today[cutoff_slot], nan=0.0)
    vw_p = np.nan_to_num(td_p.vwap_today[cutoff_slot], nan=0.0)
    cv_o = np.nansum(np.where(np.isfinite(td_o.raw_vol[:cutoff_slot + 1]), td_o.raw_vol[:cutoff_slot + 1], 0.0), axis=0)
    cv_p = np.nansum(np.where(np.isfinite(td_p.raw_vol[:cutoff_slot + 1]), td_p.raw_vol[:cutoff_slot + 1], 0.0), axis=0)
    esc_o = evaluate_pendulum_escape_slot_vec(
        px=px_o, day_high=px_o + 0.2, day_low=np.maximum(px_o - 0.2, 0.01),
        vw=vw_o, vw_prev=vw_o, cum_vol=cv_o, cum_amt=cv_o * px_o,
        obv=cv_o, maobv=cv_o * 0.9, hhmm_int=1335,
        work_ratio=_work_time_ratio_from_hhmm(1335), daily_mat=dmat_o,
    )
    esc_p = evaluate_pendulum_escape_slot_vec(
        px=px_p, day_high=px_p + 0.2, day_low=np.maximum(px_p - 0.2, 0.01),
        vw=vw_p, vw_prev=vw_p, cum_vol=cv_p, cum_amt=cv_p * px_p,
        obv=cv_p, maobv=cv_p * 0.9, hhmm_int=1335,
        work_ratio=_work_time_ratio_from_hhmm(1335), daily_mat=dmat_p,
    )
    assert np.array_equal(esc_o["escape_type"], esc_p["escape_type"])
    assert np.array_equal(esc_o["escape_score"], esc_p["escape_score"])

    reg_o = classify_intraday_regime_vec(
        px=px_o, vw=vw_o, v3=esc_o["v3"], v5=esc_o["v5"],
        day_high=px_o + 0.2, day_low=np.maximum(px_o - 0.2, 0.01),
        day_pct=np.nan_to_num(sn_o["day_pct_stock"][cutoff_slot], nan=0.0),
        mkt_med_pct=0.0, obv=cv_o, maobv=cv_o * 0.9,
        vw_slope_pct=np.zeros(n_codes, dtype=np.float32),
        abv_vw_ratio=np.full(n_codes, 0.6, dtype=np.float32),
        down_vol_share=np.full(n_codes, 0.4, dtype=np.float32),
        vwap_reject_cnt=np.zeros(n_codes, dtype=np.int32),
        am_low=np.maximum(px_o - 0.2, 0.01), pm_low=np.maximum(px_o - 0.1, 0.01),
        hhmm_int=1335,
    )
    reg_p = classify_intraday_regime_vec(
        px=px_p, vw=vw_p, v3=esc_p["v3"], v5=esc_p["v5"],
        day_high=px_p + 0.2, day_low=np.maximum(px_p - 0.2, 0.01),
        day_pct=np.nan_to_num(sn_p["day_pct_stock"][cutoff_slot], nan=0.0),
        mkt_med_pct=0.0, obv=cv_p, maobv=cv_p * 0.9,
        vw_slope_pct=np.zeros(n_codes, dtype=np.float32),
        abv_vw_ratio=np.full(n_codes, 0.6, dtype=np.float32),
        down_vol_share=np.full(n_codes, 0.4, dtype=np.float32),
        vwap_reject_cnt=np.zeros(n_codes, dtype=np.int32),
        am_low=np.maximum(px_p - 0.2, 0.01), pm_low=np.maximum(px_p - 0.1, 0.01),
        hhmm_int=1335,
    )
    assert np.array_equal(reg_o["regime"], reg_p["regime"])

    pool_o = PendulumAnomalyPool()
    pool_p = PendulumAnomalyPool()
    pool_o.warm_seed_from_daily_cube(codes, cutoff_day, cube_orig)
    pool_p.warm_seed_from_daily_cube(codes, cutoff_day, cube_pois)
    assert set(pool_o.entries.keys()) == set(pool_p.entries.keys())

    # 全市场水量、紧凑题材纯度归因与双层赛马参照系逐位一致
    v15_o = np.nansum(np.where(np.isfinite(td_o.raw_vol[max(0, cutoff_slot - 14):cutoff_slot + 1]), td_o.raw_vol[max(0, cutoff_slot - 14):cutoff_slot + 1], 0.0), axis=0)
    v15_p = np.nansum(np.where(np.isfinite(td_p.raw_vol[max(0, cutoff_slot - 14):cutoff_slot + 1]), td_p.raw_vol[max(0, cutoff_slot - 14):cutoff_slot + 1], 0.0), axis=0)
    dp_o = np.nan_to_num(sn_o["day_pct_stock"][cutoff_slot], nan=0.0)
    dp_p = np.nan_to_num(sn_p["day_pct_stock"][cutoff_slot], nan=0.0)
    vb_o = np.nan_to_num(sn_o["vwap_bias_stock"][cutoff_slot], nan=0.0)
    vb_p = np.nan_to_num(sn_p["vwap_bias_stock"][cutoff_slot], nan=0.0)
    valid_o = px_o > 0.0
    valid_p = px_p > 0.0
    w_o = compute_market_water_slot(
        cum_vol=cv_o, cum_amt=cv_o * px_o, vol_15m=v15_o, mkt_vol_15m_prev=float(np.sum(v15_o)) * 0.9,
        avg_vol_5d=dmat_o.avg_vol_5d, dp_s=dp_o, valid_mask=valid_o, hhmm_int=1335, work_ratio=_work_time_ratio_from_hhmm(1335),
    )
    w_p = compute_market_water_slot(
        cum_vol=cv_p, cum_amt=cv_p * px_p, vol_15m=v15_p, mkt_vol_15m_prev=float(np.sum(v15_p)) * 0.9,
        avg_vol_5d=dmat_p.avg_vol_5d, dp_s=dp_p, valid_mask=valid_p, hhmm_int=1335, work_ratio=_work_time_ratio_from_hhmm(1335),
    )
    assert w_o.wave_phase == w_p.wave_phase
    assert w_o.mkt_water_norm_vr == w_p.mkt_water_norm_vr
    assert np.array_equal(w_o.stock_water_conc, w_p.stock_water_conc)

    cs_o = compute_compact_sector_attribution_slot(sn_o, cutoff_slot, stock_water_conc=w_o.stock_water_conc, stock_dp=dp_o, stock_vb=vb_o)
    cs_p = compute_compact_sector_attribution_slot(sn_p, cutoff_slot, stock_water_conc=w_p.stock_water_conc, stock_dp=dp_p, stock_vb=vb_p)
    assert np.array_equal(cs_o["best_compact_fs"], cs_p["best_compact_fs"])
    assert np.array_equal(cs_o["best_compact_sec_idx"], cs_p["best_compact_sec_idx"])

    in_pool = np.ones(n_codes, dtype=bool)
    rc_o = compute_cross_sectional_race_vec(
        dp_s=dp_o, vb_s=vb_o, stock_water_conc=w_o.stock_water_conc, valid_mask=valid_o, in_pool=in_pool, water_snap=w_o,
    )
    rc_p = compute_cross_sectional_race_vec(
        dp_s=dp_p, vb_s=vb_p, stock_water_conc=w_p.stock_water_conc, valid_mask=valid_p, in_pool=in_pool, water_snap=w_p,
    )
    assert np.array_equal(rc_o["rank_vb_pct"], rc_p["rank_vb_pct"])
    assert np.array_equal(rc_o["rank_dp_pct"], rc_p["rank_dp_pct"])
    assert np.array_equal(rc_o["counter_ebb_bonus"], rc_p["counter_ebb_bonus"])

    # KineticSequenceTracker 在截断时刻逐位一致
    kt_o = KineticSequenceTracker(n_codes)
    kt_p = KineticSequenceTracker(n_codes)
    ko = kt_o.step(
        slot=cutoff_slot, hhmm_int=1335, px=px_o, vw=vw_o, v3=esc_o["v3"], v5=esc_o["v5"],
        obv=cv_o, maobv=cv_o * 0.9, close_pos=esc_o["close_pos"], regime=reg_o["regime"],
        rank_dp_pct=rc_o["rank_dp_pct"], rank_vb_pct=rc_o["rank_vb_pct"],
        delta_rank_vb_30m=rc_o["delta_rank_vb_30m"], delta_rank_dp_30m=rc_o["delta_rank_dp_30m"],
        stock_water_conc=w_o.stock_water_conc, pool_excess_dp=rc_o["pool_excess_dp"],
        counter_ebb_bonus=rc_o["counter_ebb_bonus"], in_pool=in_pool,
        is_yellow_wake=np.zeros(n_codes, dtype=bool), washout_days=np.ones(n_codes, dtype=np.int16),
        bias20_prev_pct=dmat_o.bias20_prev_pct, compact_fs=cs_o["best_compact_fs"],
    )
    kp = kt_p.step(
        slot=cutoff_slot, hhmm_int=1335, px=px_p, vw=vw_p, v3=esc_p["v3"], v5=esc_p["v5"],
        obv=cv_p, maobv=cv_p * 0.9, close_pos=esc_p["close_pos"], regime=reg_p["regime"],
        rank_dp_pct=rc_p["rank_dp_pct"], rank_vb_pct=rc_p["rank_vb_pct"],
        delta_rank_vb_30m=rc_p["delta_rank_vb_30m"], delta_rank_dp_30m=rc_p["delta_rank_dp_30m"],
        stock_water_conc=w_p.stock_water_conc, pool_excess_dp=rc_p["pool_excess_dp"],
        counter_ebb_bonus=rc_p["counter_ebb_bonus"], in_pool=in_pool,
        is_yellow_wake=np.zeros(n_codes, dtype=bool), washout_days=np.ones(n_codes, dtype=np.int16),
        bias20_prev_pct=dmat_p.bias20_prev_pct, compact_fs=cs_p["best_compact_fs"],
    )
    assert np.array_equal(ko["state"], kp["state"])
    assert np.array_equal(ko["horse_race_score"], kp["horse_race_score"])


def test_three_phase_structural_base_and_preplaced_levels(tmp_path: Path):
    """验证三段式蓄势底座（红圈压缩 + 黄圈温和放量唤醒）、预埋价位契约与 npz 往返持久化。"""
    n_days = 36
    base_d = datetime.date(2026, 11, 2)
    dates = []
    cur = base_d
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += datetime.timedelta(days=1)

    # 构造 002645 型三段式：前段异动拉升 +25% 伴 4x 爆量（落在 [t-30:t-5] 窗内）-> 缩量横盘 -> 近 2 日温和放量唤醒
    closes = np.array(
        [10.0] * 6
        + [10.2, 10.8, 11.5, 12.2, 12.5, 12.3, 12.0, 11.8, 11.7]
        + [11.6] * 11
        + [11.55, 11.65, 11.60, 11.70, 11.68, 11.75, 11.72, 11.80, 11.85, 11.85],
        dtype=np.float32,
    )
    highs = closes + 0.15
    lows = closes - 0.15
    vols = np.array(
        [1_000_000.0] * 9 + [4_000_000.0] * 3 + [1_000_000.0] * 14
        + [900_000.0] * 8 + [1_550_000.0, 1_600_000.0],
        dtype=np.float64,
    )
    # 000001 平庸无异动对照
    c_flat = np.full(n_days, 10.0, dtype=np.float32)
    v_flat = np.full(n_days, 1_000_000.0, dtype=np.float64)

    cl = np.column_stack([closes, c_flat])
    op = cl.copy()
    hi = np.column_stack([highs, c_flat + 0.05])
    lo = np.column_stack([lows, c_flat - 0.05])
    vo = np.column_stack([vols, v_flat])
    am = cl.astype(np.float64) * vo

    cube = DailyHistoryCube(dates, ("002645", "000001"), op, hi, lo, cl, vo, am, source="three-phase")
    asof = dates[-1]
    dmat = cube.slice_for_day(("002645", "000001"), asof)

    assert bool(dmat.red_circle_ok[0]) is True
    assert bool(dmat.yellow_wake_flag[0]) is True
    assert bool(dmat.higher_low_ok[0]) is True
    assert float(dmat.imp_amp_pct[0]) >= 20.0
    assert float(dmat.plat_amp_pct[0]) <= 5.0
    assert float(dmat.vol_shrink_ratio[0]) <= 0.45
    assert float(dmat.trigger_break_px[0]) == pytest.approx(float(dmat.plat_hi[0]) * 1.005, abs=0.01)
    assert float(dmat.stop_px[0]) == pytest.approx(min(float(dmat.trigger_break_px[0]) * 0.965, float(dmat.plat_lo[0]) * 0.975), abs=0.01)
    assert float(dmat.tp1_px[0]) == pytest.approx(float(dmat.trigger_break_px[0]) * 1.045, abs=0.01)
    assert bool(dmat.red_circle_ok[1]) is False

    # npz 往返持久化
    npz_p = dmat.save_npz(tmp_path / "dpm_v3.npz")
    loaded = DailyPositionMatrix.load_npz(npz_p)
    assert np.array_equal(loaded.red_circle_ok, dmat.red_circle_ok)
    assert np.array_equal(loaded.yellow_wake_flag, dmat.yellow_wake_flag)
    assert np.allclose(loaded.trigger_break_px, dmat.trigger_break_px)

    # PendulumAnomalyPool.warm_seed_from_daily_cube 正确带入 YELLOW_WAKE 与预埋价位
    pool = PendulumAnomalyPool()
    added = pool.warm_seed_from_daily_cube(("002645", "000001"), asof, cube)
    assert added == 1
    ent = pool.entries["002645"]
    assert ent.base_stage == "YELLOW_WAKE"
    assert ent.trigger_break_px == pytest.approx(float(dmat.trigger_break_px[0]), abs=0.01)
    assert ent.stop_px == pytest.approx(float(dmat.stop_px[0]), abs=0.01)
    masks = pool.get_pool_masks(("002645", "000001"))
    assert bool(masks["is_yellow_wake"][0]) is True
    assert bool(masks["is_yellow_wake"][1]) is False


def test_market_water_volume_and_tide_wave_phase():
    n = 100
    avg_v5 = np.full(n, 1_000_000.0, dtype=np.float32)
    valid = np.ones(n, dtype=bool)
    # 1. FLOOD_STRONG: Up>=55%, norm_vr>=1.0
    cv_hi = np.full(n, 850_000.0, dtype=np.float64)  # at 14:00 (u_frac=0.74) -> norm_vr=1.15
    v15 = np.full(n, 100_000.0, dtype=np.float64)
    v15[0] = 300_000.0  # 0号股显著吸水
    w1 = compute_market_water_slot(
        cum_vol=cv_hi, cum_amt=cv_hi * 10.0, vol_15m=v15, mkt_vol_15m_prev=8_000_000.0,
        avg_vol_5d=avg_v5, dp_s=np.full(n, 1.5, dtype=np.float32), valid_mask=valid,
        hhmm_int=1400, work_ratio=0.75,
    )
    assert w1.wave_phase == TIDE_WAVE_FLOOD_STRONG
    assert w1.mkt_water_norm_vr > 1.0
    assert w1.mkt_water_accel > 0.2
    assert float(w1.stock_water_conc[0]) > 2.5

    # 2. DRY_FLOOD: Up>=55%, norm_vr<1.0
    cv_lo = np.full(n, 500_000.0, dtype=np.float64)
    w2 = compute_market_water_slot(
        cum_vol=cv_lo, cum_amt=cv_lo * 10.0, vol_15m=v15, mkt_vol_15m_prev=12_000_000.0,
        avg_vol_5d=avg_v5, dp_s=np.full(n, 1.0, dtype=np.float32), valid_mask=valid,
        hhmm_int=1400, work_ratio=0.75,
    )
    assert w2.wave_phase == TIDE_WAVE_DRY_FLOOD
    assert w2.mkt_water_accel < 0.0

    # 3. PANIC_EBB: Up<35%, norm_vr>=1.0
    w3 = compute_market_water_slot(
        cum_vol=cv_hi, cum_amt=cv_hi * 10.0, vol_15m=v15, mkt_vol_15m_prev=8_000_000.0,
        avg_vol_5d=avg_v5, dp_s=np.full(n, -2.0, dtype=np.float32), valid_mask=valid,
        hhmm_int=1400, work_ratio=0.75,
    )
    assert w3.wave_phase == TIDE_WAVE_PANIC_EBB

    # 4. DRY_EBB_TAIL: Up<42%, 缩量
    w4 = compute_market_water_slot(
        cum_vol=cv_lo, cum_amt=cv_lo * 10.0, vol_15m=v15, mkt_vol_15m_prev=15_000_000.0,
        avg_vol_5d=avg_v5, dp_s=np.full(n, -1.5, dtype=np.float32), valid_mask=valid,
        hhmm_int=1400, work_ratio=0.75,
    )
    assert w4.wave_phase == TIDE_WAVE_DRY_EBB_TAIL


def test_compact_sector_attribution_prefers_pure_theme_over_broad_umbrella():
    # 0号股同时属于 220 股宽基 "新能源汽车"（15只异动=6.8%纯度）与 30 股紧凑题材 "稀土永磁"（8只异动=26.7%纯度 + 2.2x吸水）
    n_stk = 250
    codes = tuple(f"{i:06d}" for i in range(n_stk))
    sectors = ("新能源汽车", "稀土永磁")
    grp_ev = np.arange(0, 220, dtype=np.int32)
    grp_re = np.concatenate([[0], np.arange(220, 249, dtype=np.int32)])
    stock_ids = np.concatenate([grp_ev, grp_re])
    sector_ids = np.concatenate([np.zeros(len(grp_ev), dtype=np.int32), np.ones(len(grp_re), dtype=np.int32)])

    dp = np.zeros(n_stk, dtype=np.float32)
    vb = np.zeros(n_stk, dtype=np.float32)
    wc = np.full(n_stk, 0.8, dtype=np.float32)
    # 宽基仅 15 只涨，紧凑题材 8 只大涨吸水
    dp[:15] = 2.0; vb[:15] = 0.5
    dp[220:227] = 3.5; vb[220:227] = 1.2; wc[220:227] = 2.5
    wc[0] = 2.5

    snap = {
        "codes": codes,
        "sectors": sectors,
        "stock_ids": stock_ids,
        "sector_ids": sector_ids,
        "sector_score": np.array([[65.0, 62.0]], dtype=np.float32),
        "vwap_bias": np.array([[0.3, 1.0]], dtype=np.float32),
    }
    cs = compute_compact_sector_attribution_slot(snap, 0, stock_water_conc=wc, stock_dp=dp, stock_vb=vb)
    assert sectors[int(cs["best_compact_sec_idx"][0])] == "稀土永磁"
    assert float(cs["sec_compact_fs"][1]) > float(cs["sec_compact_fs"][0]) * 1.5
    top3 = get_top3_compact_sectors_for_stock(snap, 0, cs["sec_compact_fs"])
    assert top3[0][0] == "稀土永磁"


def test_cross_sectional_horse_race_and_speed():
    n = 5580
    rng = np.random.default_rng(7)
    dp = rng.normal(-1.8, 1.2, size=n).astype(np.float32)
    vb = rng.normal(-1.0, 0.6, size=n).astype(np.float32)
    wc = np.full(n, 0.9, dtype=np.float32)
    valid = np.ones(n, dtype=bool)
    in_pool = np.zeros(n, dtype=bool)
    in_pool[:150] = True
    # 0号股模拟 002645 12-24 10:10：dp 仍绿盘 -0.25%，但 vb=+0.71% 处于全市场前列 + 吸水 2.2x
    dp[0] = -0.25
    vb[0] = 0.71
    wc[0] = 2.2
    prev_rvb = np.full(n, 50.0, dtype=np.float32)
    prev_rvb[0] = 0.5

    t0 = time.perf_counter()
    w = compute_market_water_slot(
        cum_vol=np.full(n, 600_000.0, dtype=np.float64),
        cum_amt=np.full(n, 6_000_000.0, dtype=np.float64),
        vol_15m=np.full(n, 50_000.0, dtype=np.float64),
        mkt_vol_15m_prev=300_000_000.0,
        avg_vol_5d=np.full(n, 1_000_000.0, dtype=np.float32),
        dp_s=dp, valid_mask=valid, hhmm_int=1010, work_ratio=0.17,
    )
    rc = compute_cross_sectional_race_vec(
        dp_s=dp, vb_s=vb, stock_water_conc=wc, valid_mask=valid,
        in_pool=in_pool, water_snap=w, prev_rank_vb_30m=prev_rvb,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert float(rc["rank_vb_pct"][0]) >= 95.0
    assert float(rc["delta_rank_vb_30m"][0]) >= 90.0
    assert float(rc["counter_ebb_bonus"][0]) >= 15.0
    assert elapsed_ms < 5.0, f"5580-stock water+race took {elapsed_ms:.2f}ms"


def test_kinetic_sequence_k1_k2_k3_and_ecology_handoff():
    n = 5580
    kt = KineticSequenceTracker(n)
    px = np.full(n, 10.0, dtype=np.float32)
    vw = np.full(n, 10.0, dtype=np.float32)
    v3 = np.full(n, 9.9, dtype=np.float32)
    v5 = np.full(n, 9.8, dtype=np.float32)
    obv = np.full(n, 100.0, dtype=np.float64)
    maobv = np.full(n, 100.0, dtype=np.float64)
    cp = np.full(n, 0.5, dtype=np.float32)
    reg = np.zeros(n, dtype=np.int8)
    rdp = np.full(n, 50.0, dtype=np.float32)
    rvb = np.full(n, 50.0, dtype=np.float32)
    drvb = np.zeros(n, dtype=np.float32)
    drdp = np.zeros(n, dtype=np.float32)
    wc = np.full(n, 1.0, dtype=np.float32)
    pex = np.zeros(n, dtype=np.float32)
    ceb = np.zeros(n, dtype=np.float32)
    ip = np.zeros(n, dtype=bool); ip[0] = True
    yw = np.zeros(n, dtype=bool); yw[0] = True
    wd = np.zeros(n, dtype=np.int16); wd[0] = 2
    b20 = np.full(n, 1.0, dtype=np.float32)
    cfs = np.full(n, 30.0, dtype=np.float32)

    # slot=40: 0号股模拟 002645 率先冒头 (K1)
    rvb[0] = 88.2; drvb[0] = 87.7; wc[0] = 2.0; obv[0] = 150.0; ceb[0] = 17.0
    t0 = time.perf_counter()
    r1 = kt.step(
        slot=40, hhmm_int=1010, px=px, vw=vw, v3=v3, v5=v5, obv=obv, maobv=maobv,
        close_pos=cp, regime=reg, rank_dp_pct=rdp, rank_vb_pct=rvb, delta_rank_vb_30m=drvb,
        delta_rank_dp_30m=drdp, stock_water_conc=wc, pool_excess_dp=pex, counter_ebb_bonus=ceb,
        in_pool=ip, is_yellow_wake=yw, washout_days=wd, bias20_prev_pct=b20, compact_fs=cfs,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert int(r1["state"][0]) == K1_EARLY_HEAD_UP
    assert int(r1["first_mover_order"][0]) == 1
    assert elapsed_ms < 3.0, f"5580-stock KineticSequenceTracker.step took {elapsed_ms:.2f}ms"

    # slot=58: 0号股引领冲关 (K2)
    rvb[0] = 96.3; rdp[0] = 80.0; pex[0] = 2.0; cfs[0] = 68.0
    r2 = kt.step(
        slot=58, hhmm_int=1028, px=px, vw=vw, v3=v3, v5=v5, obv=obv, maobv=maobv,
        close_pos=cp, regime=reg, rank_dp_pct=rdp, rank_vb_pct=rvb, delta_rank_vb_30m=drvb,
        delta_rank_dp_30m=drdp, stock_water_conc=wc, pool_excess_dp=pex, counter_ebb_bonus=ceb,
        in_pool=ip, is_yellow_wake=yw, washout_days=wd, bias20_prev_pct=b20, compact_fs=cfs,
    )
    assert int(r2["state"][0]) == K2_CHARGE_BREAK

    # 连续锁仓至第 15 帧 -> 触发 K3_PULLBACK_HOLD
    for sl in range(59, 75):
        r3 = kt.step(
            slot=sl, hhmm_int=1045, px=px, vw=vw, v3=v3, v5=v5, obv=obv, maobv=maobv,
            close_pos=cp, regime=reg, rank_dp_pct=rdp, rank_vb_pct=rvb, delta_rank_vb_30m=drvb,
            delta_rank_dp_30m=drdp, stock_water_conc=wc, pool_excess_dp=pex, counter_ebb_bonus=ceb,
            in_pool=ip, is_yellow_wake=yw, washout_days=wd, bias20_prev_pct=b20, compact_fs=cfs,
        )
    assert int(r3["state"][0]) == K3_PULLBACK_HOLD

    # 新老生态接替测试
    eh = TideEcologyHandoffTracker()
    secs = ("老主线A", "稀土永磁")
    eh.step(
        day="2026-12-24", slot=30, hhmm_str="10:00", sectors=secs,
        sec_compact_fs=np.array([65.0, 20.0], dtype=np.float32),
        sec_water_conc=np.array([1.8, 0.9], dtype=np.float32),
        sec_rank_vb_pct=np.array([96.0, 40.0], dtype=np.float32),
        sec_k12_counts=np.array([3, 0], dtype=np.int32),
    )
    evts, bonus = eh.step(
        day="2026-12-24", slot=100, hhmm_str="11:10", sectors=secs,
        sec_compact_fs=np.array([32.0, 62.0], dtype=np.float32),
        sec_water_conc=np.array([0.7, 2.0], dtype=np.float32),
        sec_rank_vb_pct=np.array([30.0, 95.0], dtype=np.float32),
        sec_k12_counts=np.array([0, 2], dtype=np.int32),
    )
    assert len(evts) == 1
    assert evts[0]["type"] == "ECOLOGY_HANDOFF"
    assert evts[0]["new_sector"] == "稀土永磁"
    assert float(bonus[1]) == 12.0

    # 赛马领跑护盾
    assert should_apply_horse_race_shield(98.3) is True
    assert should_apply_horse_race_shield(91.0, compact_fs=70.0) is True
    assert should_apply_horse_race_shield(70.0, compact_fs=30.0) is False


def test_race_shield_exit_preserves_top_leader():
    cube = _make_cube(n_days=5, n_codes=1)
    # 模拟 002645 12-25: 09:42 冲高 +6.5%，10:10 短暂回踩至 +4.1% 但 RankDP=98.3%，随后涨停 +10.0%
    mins = [582, 610, 665]
    px = np.array([[10.65], [10.41], [11.00]], dtype=np.float32)
    vw = np.array([[10.40], [10.48], [10.70]], dtype=np.float32)
    rdp = np.array([[99.0], [98.3], [99.8]], dtype=np.float32)
    snap_t1 = {
        "latest": 2,
        "prices": px,
        "raw_vol": np.full_like(px, 1000.0),
        "vwap_today": vw,
        "vwap_bias_stock": np.zeros_like(px),
        "day_pct_stock": np.array([[6.5], [4.1], [10.0]], dtype=np.float32),
        "rank_dp_pct": rdp,
        "vwap_3d": np.array([10.0], dtype=np.float32),
    }
    common = dict(
        code="002640", entry_price=10.0, entry_day_idx=0,
        all_days=[cube.dates[0], cube.dates[1]],
        snaps_by_day={cube.dates[0]: {}, cube.dates[1]: snap_t1},
        code_idx_by_day={cube.dates[0]: {"002640": 0}, cube.dates[1]: {"002640": 0}},
        daily_cube=cube, limit_pct_val=10.0, minutes_arr=mins,
        friction_pct=0.15, hold_max_days=1,
    )
    r_plain = _simulate_forward_wave_exit(**common, exit_mode="t1_surge_lock")
    r_shield = _simulate_forward_wave_exit(**common, exit_mode="t1_surge_lock_race_shield")
    assert r_plain[9] < 6.0
    assert r_shield[9] > 9.5


def test_stock_forensic_diagnose_export_utf8(tmp_path: Path):
    cube = _make_cube(n_days=25, n_codes=2)
    ds = cube.dates[-1]
    snap = {
        "codes": ("002640", "002641"),
        "names": ("华宏测试", "对照股"),
        "sectors": ("稀土永磁", "新能源汽车"),
        "stock_ids": np.array([0, 0, 1], dtype=np.int32),
        "sector_ids": np.array([0, 1, 1], dtype=np.int32),
        "latest": 1,
        "prices": np.array([[12.2, 12.2], [12.3, 12.1]], dtype=np.float32),
        "raw_vol": np.full((2, 2), 10000.0, dtype=np.float32),
        "raw_amt": np.full((2, 2), 122000.0, dtype=np.float32),
        "vwap_today": np.array([[12.2, 12.2], [12.25, 12.15]], dtype=np.float32),
        "vwap_bias_stock": np.array([[0.0, 0.0], [0.4, -0.4]], dtype=np.float32),
        "day_pct_stock": np.array([[0.0, 0.0], [0.8, -0.8]], dtype=np.float32),
        "sector_score": np.array([[50.0, 50.0], [60.0, 45.0]], dtype=np.float32),
        "vwap_bias": np.array([[0.0, 0.0], [0.4, -0.2]], dtype=np.float32),
    }
    res = RollingMultiDayBacktester.diagnose_stock_timeline(
        {}, cube, ["002640"], days=[ds],
        snaps_bundle=({ds: snap}, {ds: {"002640": 0, "002641": 1}}, {ds: {"up_ratio_pct": 50.0, "avg_dp_pct": 0.0, "med_dp_pct": 0.0}}),
        out_dir=tmp_path,
    )
    info = res["002640"]
    md_p = Path(info["md_path"])
    json_p = Path(info["json_path"])
    assert md_p.is_file() and json_p.is_file()
    assert not md_p.read_bytes().startswith(b"\xef\xbb\xbf")
    assert not json_p.read_bytes().startswith(b"\xef\xbb\xbf")
    txt = md_p.read_text(encoding="utf-8")
    assert "差一点" in txt and "002640" in txt


def test_market_tide_water_fields_causal_and_snapshot():
    """B1 门禁：TideDay 快照透出全市场水量字段，且未来分钟篡改对截止槽位输出 Bit-Exact 无影响。"""
    import time
    from ats.fusion.market_tide import MINUTES, TideDay

    n_stk = 40
    codes = [f"000{i:03d}" for i in range(n_stk)]
    members = {
        c: (f"测{i}", "板块A" if i < 20 else "板块B")
        for i, c in enumerate(codes)
    }
    prev_anchors = {
        c: {"prev_close": 10.0, "prev_high": 10.2, "prev_low": 9.8}
        for c in codes
    }

    def _build_day(poison_future: bool):
        td = TideDay("2026-12-25", members, "2026-12-25", prev_anchors=prev_anchors)
        td.prev_avg_bar_vol[:] = 1000.0
        for s in range(40):
            if poison_future and s > 20:
                px = 20.0
                vol = 999999.0
            else:
                px = 10.0 + (0.01 * s)
                vol = 1200.0 + s * 20.0
            td.raw[s, :] = np.where(np.arange(n_stk) < 28, px, 9.95)
            td.raw_vol[s, :] = vol
            td.raw_amt[s, :] = td.raw[s, :] * vol
            td.stamps[s, :] = int(MINUTES[s]) * 60 + 59
            td.dirty.add(s)
        td.latest = 39
        t0 = time.perf_counter()
        td.calculate()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return td.snapshot(), elapsed_ms

    snap_base, ms_base = _build_day(poison_future=False)
    snap_pois, _ = _build_day(poison_future=True)

    for key in (
        "market_cum_vol",
        "market_water_vr",
        "market_water_norm_vr",
        "market_water_accel",
        "market_wave_phase",
        "market_water_summary",
        "stock_obv_strong",
        "stock_close_pos",
    ):
        assert key in snap_base

    summary = snap_base["market_water_summary"]
    assert summary["slot"] == 39
    assert summary["mkt_cum_vol"] > 0.0
    assert summary["mkt_water_norm_vr"] is not None
    assert summary["wave_short"] in ("震荡轮动", "缩量退潮", "放水退潮", "缩量虚涨", "放水涨潮")

    # 截止槽位 <= 20 必须逐位相等（Bit-Exact 零未来泄露）
    for key in (
        "market_cum_vol",
        "market_water_vr",
        "market_water_norm_vr",
        "market_water_accel",
        "market_wave_phase",
        "stock_obv_strong",
        "stock_close_pos",
    ):
        a = snap_base[key][:21]
        b = snap_pois[key][:21]
        np.testing.assert_array_equal(a, b)
    assert ms_base < 500.0
