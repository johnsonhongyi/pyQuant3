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
from ats.fusion.tide_pendulum_backtest import (
    RollingMultiDayBacktester,
    _aggregate_group,
    _enrich_anchors_from_daily_cube,
    _simulate_forward_wave_exit,
    BacktestTradeRecord,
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
