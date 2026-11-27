# -*- coding: utf-8 -*-
"""开盘即最低 (Open≈Low) + 单日 VWAP 主升观察与热榜优先排序/合并播报专项沙箱测试。"""
from __future__ import annotations

from datetime import datetime
import threading
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ats.fusion.adapter import today_str
from ats.fusion.hot_pool import HotPoolCalibratedConfig, HotPoolState, SectorPulseEngine
from ats.fusion.hot_pool_history import (
    advance_open_low_streak,
    build_history,
    merge_day,
    record_strength,
)
from ats.fusion.replay import DayReplay
from ats.fusion.sector import SectorMap, ThemeMap
import ats.fusion.shadow as shadow_module
from ats.fusion.structure_strength import build_structure_strength
from ats.ui.hot_pool_presenter import details, open_low_days_summary, presentation, project


DAY1 = "2026-11-16"
DAY2 = "2026-11-17"

DAILY_OK = {
    "vwap3": 10.20,
    "vwap5": 10.10,
    "vwap10": 9.80,
    "vwap_prev9_value": 98000.0,
    "vwap_prev9_volume": 10000.0,
    "close_pre1": 10.15,
    "hi_pre1": 10.25,
    "hi_10d": 10.25,
    "lo_pre1": 9.95,
    "lo_10d": 9.60,
    "vwap10_hold_days": 5,
    "amp_6d": 8.0,
    "ret20d": 12.0,
}


def _ts(day: str, hhmmss: str) -> float:
    return datetime.strptime(f"{day} {hhmmss}", "%Y-%m-%d %H:%M:%S").timestamp()


def _make_sector_engine(codes: list[str], sector_name: str = "软件") -> SectorPulseEngine:
    sector_map = SectorMap({c: sector_name for c in codes})
    theme_map = ThemeMap({})
    return SectorPulseEngine(sector_map=sector_map, theme_map=theme_map)


def _live_quote(
    ts: float,
    price: float = 10.30,
    open_px: float = 10.00,
    low_px: float = 10.00,
    high_px: float = 10.35,
    vwap: float = 10.15,
    volume: float = 50000.0,
    ratio: float = 1.3,
    pct: float = 3.0,
    **extra,
):
    q = {
        "price": price,
        "trade": price,
        "percent": pct,
        "open": open_px,
        "low": low_px,
        "high": high_px,
        "vwap": vwap,
        "vwap_source": "explicit",
        "volume": volume,
        "ratio": ratio,
        "ts": ts,
        "source": "sina_observer_readonly",
        "open_low_verified": True,
    }
    q.update(extra)
    return q


def test_one_cent_precision_boundary():
    q0 = _live_quote(_ts(DAY2, "10:00:00"), price=10.20, open_px=10.00, low_px=10.00, high_px=10.25)
    s0 = build_structure_strength(q0, DAILY_OK, 9.80)
    assert s0["open_low_verified"] is True
    assert s0["open_approx_low"] is True
    assert s0["open_low_diff_cents"] == 0
    assert s0["real_vwap_supported"] is True
    assert s0["open_low_vwap_frame"] is True

    q1 = _live_quote(_ts(DAY2, "10:00:00"), price=10.20, open_px=10.00, low_px=9.99, high_px=10.25)
    s1 = build_structure_strength(q1, DAILY_OK, 9.80)
    assert s1["open_approx_low"] is True
    assert s1["open_low_diff_cents"] == 1
    assert s1["open_low_vwap_frame"] is True

    # 仅上行 1 分钱不满足 >= 2 分钱门槛
    q_up1 = _live_quote(_ts(DAY2, "10:00:00"), price=10.01, open_px=10.00, low_px=10.00, high_px=10.02, vwap=10.00)
    s_up1 = build_structure_strength(q_up1, DAILY_OK, 9.80)
    assert s_up1["open_approx_low"] is True
    assert s_up1["open_low_vwap_frame"] is False

    # 百元股差 2 分钱：严格拒绝（不按股价比例放大）
    daily_100 = dict(DAILY_OK, vwap3=101.0, vwap5=100.0, vwap10=98.0, close_pre1=100.5, hi_pre1=100.8, hi_10d=100.8)
    q_100 = _live_quote(
        _ts(DAY2, "10:00:00"),
        price=101.20, open_px=100.00, low_px=99.98, high_px=101.30, vwap=100.50,
    )
    s_100 = build_structure_strength(q_100, daily_100, 98.0)
    assert s_100["open_approx_low"] is False
    assert s_100["open_low_diff_cents"] is None
    assert s_100["open_low_vwap_frame"] is False

    # 异常倒挂 open < low：拒绝
    q_inv = _live_quote(_ts(DAY2, "10:00:00"), price=10.20, open_px=9.99, low_px=10.00, high_px=10.25)
    s_inv = build_structure_strength(q_inv, DAILY_OK, 9.80)
    assert s_inv["open_low_verified"] is False
    assert s_inv["open_approx_low"] is False
    assert s_inv["open_low_vwap_frame"] is False


def test_missing_and_fallback_rejected(monkeypatch, tmp_path):
    now = _ts(DAY2, "10:05:00")
    # 1) 直接结构检查：vwap_source="unavailable"、一字板、回退open_low_verified=False
    s_no_vw = build_structure_strength(
        _live_quote(now, vwap=10.10, vwap_source="unavailable"), DAILY_OK, 9.80
    )
    assert s_no_vw["real_vwap_supported"] is False
    assert s_no_vw["open_low_vwap_frame"] is False

    s_one_word = build_structure_strength(
        _live_quote(now, price=11.00, open_px=11.00, low_px=11.00, high_px=11.00, vwap=11.00),
        DAILY_OK, 9.80,
    )
    assert s_one_word["open_approx_low"] is False
    assert s_one_word["open_low_vwap_frame"] is False

    s_unverified = build_structure_strength(
        _live_quote(now, open_low_verified=False), DAILY_OK, 9.80
    )
    assert s_unverified["open_low_verified"] is False
    assert s_unverified["open_approx_low"] is False
    assert s_unverified["open_low_vwap_frame"] is False

    # 2) shadow._step_hot_pool_frame 缺 open/low、缺 vwap、跨日或过期报价
    shadow = shadow_module.FusionShadow(root=str(tmp_path))
    shadow.hot_pool.notifications_enabled = False
    shadow._hot_pool_seeded_day = DAY2
    shadow._last_hot_pool_save_ts = now
    monkeypatch.setattr("ats.fusion.context.get_daily_context", lambda: SimpleNamespace(ok=True, asof=lambda c, d: DAILY_OK))

    captured_quotes = {}
    orig_step_frame = shadow.hot_pool.step_frame

    def spy_step_frame(*args, **kwargs):
        captured_quotes.update(kwargs.get("quotes_map") or {})
        return orig_step_frame(*args, **kwargs)

    shadow.hot_pool.step_frame = spy_step_frame

    df = pd.DataFrame(
        {
            "trade": [10.40, 10.40, 10.40, 10.40],
            "percent": [3.0, 3.0, 3.0, 3.0],
            "open": [np.nan, 10.00, 10.00, 10.00],       # 000001 缺 open
            "low": [10.00, np.nan, 10.00, 10.00],        # 000002 缺 low
            "high": [10.45, 10.45, 10.45, 10.45],
            "vol": [50000.0, 50000.0, 50000.0, 50000.0],
            "vol_ratio": [1.5, 1.5, 1.5, 1.5],
            "vwap": [10.20, 10.20, np.nan, 10.20],       # 000003 缺 vwap
            "dt": [DAY2, DAY2, DAY2, DAY1],              # 000004 跨交易日
            "ts": [now, now, now, now],
        },
        index=["000001", "000002", "000003", "000004"],
    )
    df.attrs["quote_source"] = "sina_observer_readonly"
    shadow.step_hot_pool(df, now)

    assert captured_quotes["000001"]["open_low_verified"] is False
    assert captured_quotes["000002"]["open_low_verified"] is False
    assert captured_quotes["000003"]["vwap_source"] == "unavailable"
    assert captured_quotes["000004"]["open_low_verified"] is False
    for c in ("000001", "000002", "000003", "000004"):
        st = shadow.hot_pool.seats.get(c)
        if st is not None:
            assert st.evidence.get("open_low_vwap_confirmed") is not True


def test_streak_confirmation_and_duplicate_quote_ts():
    t0 = _ts(DAY2, "09:40:00")
    # 1) 纯函数跨帧状态测试
    f1, l1, s1, c1 = advance_open_low_streak(0.0, 0.0, 0, t0, True)
    assert (f1, l1, s1, c1) == (t0, t0, 1, False)

    # 重复时间戳不累加、不提前确认
    f_dup, l_dup, s_dup, c_dup = advance_open_low_streak(f1, l1, s1, t0, True)
    assert (f_dup, l_dup, s_dup, c_dup) == (t0, t0, 1, False)

    # 未满 30 秒的高频帧：保持第 1 帧延续，不提前确认
    f2, l2, s2, c2 = advance_open_low_streak(f1, l1, s1, t0 + 12.0, True)
    assert (f2, l2, s2, c2) == (t0, t0 + 12.0, 1, False)

    # 满 30 秒且间隔 <= 240 秒：确认
    f3, l3, s3, c3 = advance_open_low_streak(f2, l2, s2, t0 + 32.0, True)
    assert (f3, l3, s3, c3) == (t0, t0 + 32.0, 2, True)

    # 间隔 > 240 秒：当前有效帧作为新序列第 1 帧重启
    f4, l4, s4, c4 = advance_open_low_streak(f3, l3, s3, t0 + 300.0, True)
    assert (f4, l4, s4, c4) == (t0 + 300.0, t0 + 300.0, 1, False)

    # 失效清零
    assert advance_open_low_streak(f4, l4, s4, t0 + 340.0, False) == (0.0, 0.0, 0, False)

    # 2) 状态机端到端推帧 + 跨日重置
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.notifications_enabled = False
    daily_fn = lambda c, d: DAILY_OK

    state.step_frame(DAY1, t0, {"000001": _live_quote(t0)}, daily_fn)
    st = state.seats["000001"]
    assert st.evidence["open_low_vwap_streak"] == 1
    assert st.evidence["open_low_vwap_confirmed"] is False

    # 高频 15 秒帧
    state.step_frame(DAY1, t0 + 15.0, {"000001": _live_quote(t0 + 15.0)}, daily_fn)
    assert st.evidence["open_low_first_valid_ts"] == t0
    assert st.evidence["open_low_vwap_streak"] == 1
    assert st.evidence["open_low_vwap_confirmed"] is False

    # 满 35 秒确认
    state.step_frame(DAY1, t0 + 35.0, {"000001": _live_quote(t0 + 35.0)}, daily_fn)
    assert st.evidence["open_low_vwap_confirmed"] is True
    assert st.evidence["structure_strength"]["open_low_vwap_confirmed"] is True

    # 跨日重置
    t_next = _ts(DAY2, "09:35:00")
    state.step_frame(DAY2, t_next, {"000001": _live_quote(t_next, open_px=10.30, low_px=10.10)}, daily_fn)
    st_next = state.seats["000001"]
    assert st_next.evidence["open_low_vwap_confirmed"] is False
    assert st_next.evidence["open_low_vwap_streak"] == 0


def test_intraday_confirmed_vs_close_held_after_new_low():
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.notifications_enabled = False
    daily_fn = lambda c, d: DAILY_OK

    t1 = _ts(DAY2, "09:40:00")
    t2 = _ts(DAY2, "09:41:00")
    state.step_frame(DAY2, t1, {"000001": _live_quote(t1)}, daily_fn)
    state.step_frame(DAY2, t2, {"000001": _live_quote(t2)}, daily_fn)

    st = state.seats["000001"]
    assert st.evidence["open_low_vwap_confirmed"] is True
    row = state.observation_history["000001"][-1]
    assert row["open_low_intraday_confirmed"] is True
    assert row["open_low_latest_held"] is True
    assert row["open_low_close_held"] is None

    # 午后跌破开盘价 2 分钱
    t3 = _ts(DAY2, "14:00:00")
    state.step_frame(
        DAY2, t3,
        {"000001": _live_quote(t3, price=10.25, open_px=10.00, low_px=9.98, high_px=10.35)},
        daily_fn,
    )
    info = presentation(st, state.observation_history["000001"], t3, current_day=DAY2)
    assert info["open_low_confirmed"] is False
    assert "·光脚主升" not in info["label"]
    row = state.observation_history["000001"][-1]
    assert row["open_low_intraday_confirmed"] is True
    assert row["open_low_latest_held"] is False
    assert row["open_low_close_held"] is None

    # 收盘快照到达 (event_ts >= 15:00 且 q_ts in 14:57~15:05)
    t_close_q = _ts(DAY2, "15:00:00")
    t_close_ev = _ts(DAY2, "15:00:30")
    state.step_frame(
        DAY2, t_close_ev,
        {"000001": _live_quote(t_close_q, price=10.25, open_px=10.00, low_px=9.98, high_px=10.35)},
        daily_fn,
    )
    row = state.observation_history["000001"][-1]
    assert row["open_low_intraday_confirmed"] is True
    assert row["open_low_close_held"] is False


def test_same_frame_transition_merges_alert_reason():
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.notifications_enabled = True
    delivered_msgs = []
    state.alert_callback = lambda code, name, reason: (delivered_msgs.append((code, name, reason)), True)[1]

    # 预置候选，首帧尚未站上 10V 且不满足底部席位（amp_6d=25），先积累光脚第 1 帧
    daily_high_10v = dict(DAILY_OK, vwap10=10.45, vwap_prev9_value=104500.0, amp_6d=25.0)
    t1 = _ts(DAY2, "09:40:00")
    # 激活为独立候选以积累 streak，但首帧 price < vwap10 且 amp_6d > underwater_max_amp，保持 NONE
    state.seed_from_daily_context(DAY2, ["000001"], lambda c, d: dict(daily_high_10v, is_structure_prejudged=True), seed_ts=t1 - 600)

    state.step_frame(
        DAY2, t1,
        {"000001": _live_quote(t1, price=10.25, open_px=10.00, low_px=10.00, high_px=10.26, vwap=10.10)},
        lambda c, d: daily_high_10v,
    )
    assert state.seats["000001"].seat == "NONE"
    assert state.seats["000001"].evidence["open_low_vwap_streak"] == 1
    assert len(delivered_msgs) == 0

    # 第 2 帧同时站上 10V 入席 TREND_WATCH 且完成连续 2 帧光脚确认
    t2 = _ts(DAY2, "09:40:45")
    state.step_frame(
        DAY2, t2,
        {"000001": _live_quote(t2, price=10.55, open_px=10.00, low_px=10.00, high_px=10.56, vwap=10.25)},
        lambda c, d: daily_high_10v,
    )
    assert state.seats["000001"].seat == "TREND_WATCH"
    assert len(delivered_msgs) == 1
    assert len(state.alerts_log) == 1
    al = state.alerts_log[0]
    assert al["transition"] == "FIRST_OBSERVED_TREND"
    assert al.get("merged_open_low_vwap") is True
    assert al["reason"].endswith("_open_low")

    # 第 3 帧不得再发独立 OPEN_LOW_VWAP_CONFIRMED 通知
    t3 = _ts(DAY2, "09:41:30")
    state.step_frame(
        DAY2, t3,
        {"000001": _live_quote(t3, price=10.60, open_px=10.00, low_px=10.00, high_px=10.62, vwap=10.30)},
        lambda c, d: daily_high_10v,
    )
    assert len(delivered_msgs) == 1


def test_carried_seat_independent_alert_and_restart_dedup():
    state = HotPoolState(sector_engine=_make_sector_engine(["000001", "000002"]))
    state.notifications_enabled = True
    delivered_msgs = []
    state.alert_callback = lambda code, name, reason: (delivered_msgs.append((code, name, reason)), True)[1]

    # 昨日状态：000001 为实时核验+收盘守住；000002 为分钟代理
    from ats.fusion.hot_pool import StockSeatState
    carried = {
        "000001": StockSeatState(code="000001", trade_date=DAY1, seat="TREND_WATCH", primary_sector="industry:软件", first_observed_ts=_ts(DAY1, "10:00:00")),
        "000002": StockSeatState(code="000002", trade_date=DAY1, seat="TREND_WATCH", primary_sector="industry:软件", first_observed_ts=_ts(DAY1, "10:00:00")),
    }
    state.carry_from_previous_day(DAY2, carried, carry_ts=_ts(DAY2, "09:25:00"))
    state.observation_history["000001"] = [{
        "trade_date": DAY1,
        "first_ts": _ts(DAY1, "09:35:00"),
        "last_ts": _ts(DAY1, "15:00:00"),
        "open_low_verified": True,
        "open_low_proxy": False,
        "open_low_intraday_confirmed": True,
        "open_low_close_held": True,
        "open_low_by_quality": {"verified:v2:test": {"confirmed": True, "close_held": True}},
    }]
    state.observation_history["000002"] = [{
        "trade_date": DAY1,
        "first_ts": _ts(DAY1, "09:35:00"),
        "last_ts": _ts(DAY1, "15:00:00"),
        "open_low_verified": False,
        "open_low_proxy": True,
        "open_low_intraday_confirmed": True,
        "open_low_close_held": True,
        "open_low_by_quality": {"proxy:v2:test": {"confirmed": True, "close_held": True}},
    }]

    # 连续在 3 个相邻 3 分钟桶 (09:36, 09:39, 09:42) 内以 <=60s 采样递增成交量/价格，触发真实 local_turnover.continuous_positive
    times_seq = [
        (_ts(DAY2, "09:35:50"), 10.01, 9.95, 5000, 0.1),   # 初始化基准
        (_ts(DAY2, "09:36:30"), 10.03, 9.95, 8000, 0.3),   # 桶 1 (09:36)
        (_ts(DAY2, "09:37:20"), 10.05, 9.95, 11000, 0.5),
        (_ts(DAY2, "09:38:10"), 10.08, 9.95, 14000, 0.8),
        (_ts(DAY2, "09:39:00"), 10.12, 9.95, 18000, 1.2),  # 桶 2 (09:39)
        (_ts(DAY2, "09:39:50"), 10.16, 9.95, 22000, 1.6),
        (_ts(DAY2, "09:40:40"), 10.20, 9.95, 26000, 2.0),
        (_ts(DAY2, "09:41:30"), 10.25, 9.95, 30000, 2.5),
        (_ts(DAY2, "09:42:10"), 10.30, 10.00, 35000, 3.0),  # 桶 3 (09:42) + 第 1 帧有效光脚
        (_ts(DAY2, "09:42:25"), 10.32, 10.00, 38000, 3.2),  # < 30s，不提前确认
        (_ts(DAY2, "09:42:50"), 10.35, 10.00, 42000, 3.5),  # >= 30s，正式确认且 local_turnover.continuous_positive=True
    ]
    for idx_step, (ts_s, px_s, low_s, vol_s, pct_s) in enumerate(times_seq):
        q_step = {
            "000001": _live_quote(ts_s, price=px_s, open_px=10.00, low_px=low_s, high_px=px_s + 0.02, vwap=10.02, volume=vol_s, pct=pct_s),
            "000002": _live_quote(ts_s, price=px_s, open_px=10.00, low_px=low_s, high_px=px_s + 0.02, vwap=10.02, volume=vol_s, pct=pct_s),
        }
        state.step_frame(DAY2, ts_s, q_step, lambda c, d: DAILY_OK)
        if idx_step < len(times_seq) - 1:
            assert len(delivered_msgs) == 0
    assert len(delivered_msgs) == 2

    msg_by_code = {code: reason for code, _name, reason in delivered_msgs}
    assert f"{DAY1}开盘接近最低并守住分时均价，今日再次确认" in msg_by_code["000001"]
    assert "历史收盘核验1次，今日盘中再次确认" in msg_by_code["000001"]
    assert "量价承接确认" in msg_by_code["000001"]
    assert "主动买盘" not in msg_by_code["000001"]

    assert f"{DAY1}(分钟代理)曾现开盘接近最低，今日确认" in msg_by_code["000002"]
    assert "昨日开盘接近最低并守住分时均价" not in msg_by_code["000002"]
    assert "主动买盘" not in msg_by_code["000002"]

    # 持久化恢复后不再重复播报
    restored = HotPoolState.from_dict(state.to_dict())
    restored_msgs = []
    restored.alert_callback = lambda code, name, reason: (restored_msgs.append((code, name, reason)), True)[1]
    t4 = _ts(DAY2, "09:43:30")
    restored.step_frame(
        DAY2, t4,
        {
            "000001": _live_quote(t4, price=10.35, open_px=10.00, low_px=10.00, high_px=10.36, vwap=10.18, volume=40000, pct=3.5),
            "000002": _live_quote(t4, price=10.35, open_px=10.00, low_px=10.00, high_px=10.36, vwap=10.18, volume=40000, pct=3.5),
        },
        lambda c, d: DAILY_OK,
    )
    assert len(restored_msgs) == 0


def test_notification_switch_and_delivery_state(monkeypatch):
    # Case 1: notifications_enabled=False 时不占用 OPEN_LOW_VWAP_CONFIRMED 去重键，开启后可补发
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.notifications_enabled = False
    delivered = []
    state.alert_callback = lambda code, name, reason: (delivered.append((code, reason)), True)[1]
    from ats.fusion.hot_pool import StockSeatState
    state.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY2, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))

    t1, t2, t3 = _ts(DAY2, "09:40:00"), _ts(DAY2, "09:40:40"), _ts(DAY2, "09:41:20")
    state.step_frame(DAY2, t1, {"000001": _live_quote(t1)}, lambda c, d: DAILY_OK)
    state.step_frame(DAY2, t2, {"000001": _live_quote(t2)}, lambda c, d: DAILY_OK)
    assert len(delivered) == 0
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") not in state._emitted_alert_keys

    state.notifications_enabled = True
    state.step_frame(DAY2, t3, {"000001": _live_quote(t3)}, lambda c, d: DAILY_OK)
    assert len(delivered) == 1
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") in state._emitted_alert_keys

    # Case 2: 投递失败（回调抛异常）时不占用去重键，from_dict 也不误还原该键，恢复后可重发
    state_fail = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state_fail.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY2, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))

    def failing_cb(code, name, reason):
        raise RuntimeError("tts channel busy")

    state_fail.alert_callback = failing_cb
    state_fail.step_frame(DAY2, t1, {"000001": _live_quote(t1)}, lambda c, d: DAILY_OK)
    state_fail.step_frame(DAY2, t2, {"000001": _live_quote(t2)}, lambda c, d: DAILY_OK)
    assert state_fail.alerts_log[-1]["notification_delivered"] is False
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") not in state_fail._emitted_alert_keys

    restored_fail = HotPoolState.from_dict(state_fail.to_dict())
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") not in restored_fail._emitted_alert_keys
    recovered_msgs = []
    restored_fail.alert_callback = lambda code, name, reason: (recovered_msgs.append(reason), True)[1]
    restored_fail.alerts_log[-1]["notification_retry_after"] = 0
    monkeypatch.setattr("ats.fusion.hot_pool._is_running_pytest", lambda: False)
    restored_fail.step_frame(DAY2, t3, {"000001": _live_quote(t3)}, lambda c, d: DAILY_OK)
    assert len(recovered_msgs) == 1
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") in restored_fail._emitted_alert_keys

    # Case 3: 容量挤出（st.seat != alert["seat"]）不投递也不占用新形态去重键
    state_cap = HotPoolState(sector_engine=_make_sector_engine(["000001", "000002"]))
    state_cap.config.max_trend_watch = 1
    cap_msgs = []
    state_cap.alert_callback = lambda code, name, reason: (cap_msgs.append((code, reason)), True)[1]
    state_cap.carry_from_previous_day(DAY2, {"000002": StockSeatState(code="000002", trade_date=DAY2, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))
    state_cap.seed_from_daily_context(DAY2, ["000001"], lambda c, d: dict(DAILY_OK, is_structure_prejudged=True), seed_ts=t1 - 600)
    # 000002 分更高占据唯一席位，000001 在帧内被挤出
    state_cap.step_frame(
        DAY2, t1,
        {
            "000001": _live_quote(t1, price=10.10, vwap=10.05, pct=1.0),
            "000002": _live_quote(t1, price=10.80, open_px=10.50, low_px=10.40, high_px=10.85, vwap=10.60, pct=8.0),
        },
        lambda c, d: DAILY_OK,
    )
    assert state_cap.seats["000001"].seat == "NONE"
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") not in state_cap._emitted_alert_keys


def test_presenter_priority_sort_invariants():
    from ats.fusion.hot_pool import StockSeatState

    now = _ts(DAY2, "10:30:00")

    def _stock(code: str, score: float, preferred_cap: bool, open_low_confirmed: bool,
               local_pos: bool = False, extension_penalty: float = 0.0):
        return StockSeatState(
            code=code,
            trade_date=DAY2,
            seat="TREND_WATCH",
            primary_sector="industry:软件",
            price=10.30,
            watch_score=score,
            last_valid_ts=now,
            evidence={
                "freshness": "same_day",
                "last_quote_ts": now,
                "selection_evidence": {"status": "valid", "source_ts": now, "preferred_cap": preferred_cap},
                "local_turnover": {
                    "last_ts": now,
                    "continuous_positive": local_pos,
                    "expanding": local_pos,
                },
                "structure_strength": {
                    "stage": "TREND_HOLD",
                    "score": score,
                    "qualified": True,
                    "vwap_extension_penalty": extension_penalty,
                    "open_low_vwap_confirmed": open_low_confirmed,
                },
            },
        )

    # P1 (local_pos=True) 永远排在 P2 之前；同 P2 同 preferred_cap 下光脚确认前移；追高(extension_penalty > 0)不前移
    s_p1 = _stock("000001", score=80.0, preferred_cap=False, open_low_confirmed=False, local_pos=True)
    s_p2_high = _stock("000002", score=95.0, preferred_cap=False, open_low_confirmed=False)
    s_p2_ol = _stock("000003", score=82.0, preferred_cap=False, open_low_confirmed=True)
    s_p2_chasing = _stock("000004", score=90.0, preferred_cap=False, open_low_confirmed=True, extension_penalty=3.0)
    s_p2_cap = _stock("000005", score=70.0, preferred_cap=True, open_low_confirmed=False)

    rows, _ = project([s_p2_high, s_p2_ol, s_p1, s_p2_chasing, s_p2_cap], {}, now, {"sort": "priority"})
    codes_prio = [s.code for s, _ in rows]
    # 000001 (P1) > 000005 (P2 + preferred_cap) > 000003 (P2 + open_low_confirmed) > 000002 (P2 score 95) > 000004 (P2 chasing score 90)
    assert codes_prio == ["000001", "000005", "000003", "000002", "000004"]

    info_by_code = {s.code: info for s, info in rows}
    assert info_by_code["000003"]["open_low_confirmed"] is True
    assert "·光脚主升" in info_by_code["000003"]["label"]
    assert info_by_code["000004"]["open_low_confirmed"] is False
    assert "·光脚主升" not in info_by_code["000004"]["label"]

    # sort="score" 模式下严格按 score 排序
    rows_score, _ = project([s_p2_high, s_p2_ol, s_p1, s_p2_chasing, s_p2_cap], {}, now, {"sort": "score"})
    assert [s.code for s, _ in rows_score] == ["000002", "000004", "000003", "000001", "000005"]


def test_observation_does_not_change_seat_scores():
    t1 = _ts(DAY2, "09:40:00")
    t2 = _ts(DAY2, "09:40:40")

    def _run(open_px: float, low_px: float):
        st_machine = HotPoolState(sector_engine=_make_sector_engine(["000001", "000002"]))
        st_machine.notifications_enabled = False
        q1 = {
            "000001": _live_quote(t1, price=10.30, open_px=open_px, low_px=low_px, high_px=10.35, vwap=10.15, ratio=1.3),
            "000002": _live_quote(t1, price=10.40, open_px=10.20, low_px=10.05, high_px=10.42, vwap=10.25, ratio=1.4),
        }
        q2 = {
            "000001": _live_quote(t2, price=10.32, open_px=open_px, low_px=low_px, high_px=10.35, vwap=10.15, ratio=1.3),
            "000002": _live_quote(t2, price=10.42, open_px=10.20, low_px=10.05, high_px=10.42, vwap=10.25, ratio=1.4),
        }
        st_machine.step_frame(DAY2, t1, q1, lambda c, d: DAILY_OK)
        st_machine.step_frame(DAY2, t2, q2, lambda c, d: DAILY_OK)
        return st_machine

    m_ol = _run(10.00, 10.00)
    m_normal = _run(10.00, 9.80)

    s1_ol = m_ol.seats["000001"]
    s1_norm = m_normal.seats["000001"]
    assert s1_ol.evidence["open_low_vwap_confirmed"] is True
    assert s1_norm.evidence["open_low_vwap_confirmed"] is False

    assert s1_ol.evidence["structure_strength"]["score"] == s1_norm.evidence["structure_strength"]["score"]
    assert s1_ol.evidence["seat_scores"] == s1_norm.evidence["seat_scores"]
    assert s1_ol.watch_score == s1_norm.watch_score
    assert s1_ol.seat == s1_norm.seat
    assert m_ol.prime_leader_by_sector == m_normal.prime_leader_by_sector


def test_history_close_unknown_and_replay_open_source():
    # 1) record_strength 上午报价不写入 open_low_close_held
    hist = {}
    record_strength(
        hist, "000001", DAY2, _ts(DAY2, "11:29:00"), 10.30,
        {"stage": "TREND_HOLD", "score": 80.0, "qualified": True, "open_approx_low": True,
         "real_vwap_supported": True, "open_low_verified": True, "open_low_vwap_confirmed": True},
        "live_snapshot", is_session_close=False,
    )
    assert hist["000001"][0]["open_low_close_held"] is None

    # 2) 旧档案缺字段 -> open_low_days_summary 返回 unknown，details 展示未知
    old_hist = [{"trade_date": DAY1, "last_ts": _ts(DAY1, "15:00:00"), "stage": "TREND_HOLD", "score": 80.0}]
    summary_old = open_low_days_summary(old_hist, [DAY1, DAY2], current_day=DAY2)
    assert summary_old["status"] == "unknown"
    assert summary_old["close_held_days"] is None
    from ats.fusion.hot_pool import StockSeatState
    dummy_st = StockSeatState(code="000001", trade_date=DAY2, seat="TREND_WATCH", last_valid_ts=_ts(DAY2, "10:00:00"))
    info_old = presentation(dummy_st, old_hist, _ts(DAY2, "10:00:00"), current_day=DAY2)
    html_old = details(dummy_st, old_hist, info_old)
    assert "光脚主升观察" in html_old and "未知" in html_old

    # 3) 分钟缓存回放：首根 09:30 bar 作为开盘代理，连续 3m bar (09:30, 09:33, 09:36) 确认主升，14:57 末根到达收盘后置 close_held，缺早盘首窗不作光脚
    dtype = [("time", "i8")] + [(n, "f8") for n in ("open", "high", "low", "close", "volume")]
    # 000001: 09:30, 09:33, 09:36, 14:57, 15:00(哨兵确认前几根)
    arr1 = np.zeros(5, dtype=dtype)
    arr1["time"] = [
        int(_ts(DAY1, "09:30:00")),
        int(_ts(DAY1, "09:33:00")),
        int(_ts(DAY1, "09:36:00")),
        int(_ts(DAY1, "14:57:00")),
        int(_ts(DAY1, "15:00:00")),
    ]
    arr1["open"] = [10.00, 10.10, 10.18, 10.25, 10.30]
    arr1["low"] = [10.00, 10.05, 10.12, 10.20, 10.28]
    arr1["high"] = [10.12, 10.20, 10.26, 10.32, 10.35]
    arr1["close"] = [10.10, 10.18, 10.24, 10.30, 10.32]
    arr1["volume"] = [2000.0, 2000.0, 2000.0, 2000.0, 2000.0]

    # 000002: 缺 09:30~09:33 开盘首窗（从 10:00 开始）
    arr2 = np.zeros(3, dtype=dtype)
    arr2["time"] = [int(_ts(DAY1, "10:00:00")), int(_ts(DAY1, "10:03:00")), int(_ts(DAY1, "10:06:00"))]
    arr2["open"] = [10.00, 10.10, 10.20]
    arr2["low"] = [10.00, 10.05, 10.15]
    arr2["high"] = [10.12, 10.20, 10.25]
    arr2["close"] = [10.10, 10.18, 10.22]
    arr2["volume"] = [2000.0, 2000.0, 2000.0]

    replay = DayReplay(cache={"000001": arr1, "000002": arr2})
    series1 = replay._read_day("000001", DAY1)
    assert "bar_time" in series1
    assert int(series1["bar_time"][0]) == int(_ts(DAY1, "09:30:00"))

    ctx = SimpleNamespace(ok=True, asof=lambda c, d: DAILY_OK)
    # 截断到 DAY1 14:58（未满 15:00）：不应写入 open_low_close_held
    h_mid, _ = build_history(replay, ctx, _ts(DAY1, "14:58:00"))
    r1_mid = h_mid["000001"][0]
    assert r1_mid["open_low_proxy"] is True
    assert r1_mid["open_low_verified"] is False
    assert r1_mid["open_low_intraday_confirmed"] is True
    assert r1_mid["open_low_close_held"] is None

    # 截断到 DAY1 15:05（已过收盘）：写入 open_low_close_held=True
    h_end, _ = build_history(replay, ctx, _ts(DAY1, "15:05:00"))
    r1_end = h_end["000001"][0]
    assert r1_end["open_low_proxy"] is True
    assert r1_end["open_low_verified"] is False
    assert r1_end["strength"]["evidence_quality"] == "minute_proxy"
    assert r1_end["open_low_close_held"] is True

    r2_end = h_end["000002"][0]
    assert r2_end["open_low_proxy"] is False
    assert r2_end["open_low_verified"] is False
    assert r2_end["open_low_intraday_confirmed"] is False


def test_daily_open_low_precompute_gate_and_atomic_publish(monkeypatch, tmp_path):
    from JohnsonUtil import commonTips as cct
    monkeypatch.setattr(cct, "compute_lastdays", 2, raising=False)
    now_d1 = _ts(DAY1, "09:40:00")
    now_d2 = _ts(DAY2, "09:40:00")
    shadow = shadow_module.FusionShadow(root=str(tmp_path))

    # 1) 整帧缺 lasth1d：不认领、不设置 completed_day
    df_incomplete = pd.DataFrame(
        {"lasto1d": [10.0], "lastl1d": [10.0], "lastp1d": [10.2], "dt": [DAY1]},
        index=["000001"],
    )
    shadow._maybe_precompute_daily_open_low(df_incomplete, now_d1)
    assert shadow._daily_open_low_completed_day == ""

    # 2) 日期不对齐（昨日帧冒充今日）：不认领
    df_wrong_day = pd.DataFrame(
        {"lasto1d": [10.0], "lastl1d": [10.0], "lasth1d": [10.3], "lastp1d": [10.2], "dt": [DAY1]},
        index=["000001"],
    )
    shadow._maybe_precompute_daily_open_low(df_wrong_day, now_d2)
    assert shadow._daily_open_low_completed_day == ""

    # 3) 完整帧：000001 第1天光脚阳线、第2天光脚假阴上涨(C > C3)；000002 停牌缺值 -> unknown
    df_d1 = pd.DataFrame(
        {
            "lasto1d": [10.00, np.nan],
            "lastl1d": [10.00, np.nan],
            "lasth1d": [10.40, np.nan],
            "lastp1d": [10.30, np.nan],
            "lasto2d": [9.80, np.nan],
            "lastl2d": [9.79, np.nan],
            "lasth2d": [10.00, np.nan],
            "lastp2d": [9.70, np.nan],
            "lastp3d": [9.50, np.nan],
            "dt": [DAY1, DAY1],
        },
        index=["000001", "000002"],
    )
    df_d1.attrs.update(daily_open_low_complete=True, daily_open_low_immutable=True, daily_open_low_expected_codes=list(df_d1.index), daily_open_low_expected_window=2)
    shadow._maybe_precompute_daily_open_low(df_d1, now_d1)
    assert shadow._daily_open_low_completed_day == DAY1
    info1 = shadow.get_daily_open_low_info("000001", DAY1)
    assert info1["status"] == "ok"
    assert info1["bullish_days"] == 1
    assert info1["rising_days"] == 2
    assert info1["prev1_bullish"] is True
    assert info1["prev1_rising"] is True
    assert shadow.get_daily_open_low_info("000002", DAY1)["status"] == "unknown"
    # 读取端核对日期：用 DAY2 读 DAY1 状态返回 unknown
    assert shadow.get_daily_open_low_info("000001", DAY2)["status"] == "unknown"

    # 同日第 2 帧不再重算
    prev_perf = dict(shadow._daily_open_low_perf)
    monkeypatch.setattr(shadow, "_daily_open_low_perf", {"sentinel": 1.0})
    shadow._maybe_precompute_daily_open_low(df_d1, now_d1 + 10)
    assert shadow._daily_open_low_perf == {"sentinel": 1.0}
    shadow._daily_open_low_perf = prev_perf

    # 4) 跨日并发交错测试 A：D1 仍在计算中，D2 完成发布后，D1 正常完成不得覆盖 D2 或动 D2 in_flight
    monkeypatch.setattr(cct, "compute_lastdays", 1, raising=False)
    shadow_a = shadow_module.FusionShadow(root=str(tmp_path / "a"))
    d1_entered = threading.Event()
    d1_release = threading.Event()
    orig_rint = np.rint

    def slow_d1_rint(x, *args, **kwargs):
        if threading.current_thread().name == "D1Worker":
            d1_entered.set()
            d1_release.wait(timeout=3.0)
        return orig_rint(x, *args, **kwargs)

    monkeypatch.setattr(np, "rint", slow_d1_rint)

    df_full_d1 = pd.DataFrame(
        {"lasto1d": [10.0], "lastl1d": [10.0], "lasth1d": [10.3], "lastp1d": [10.2], "dt": [DAY1]},
        index=["000001"],
    )
    df_full_d2 = pd.DataFrame(
        {"lasto1d": [20.0], "lastl1d": [20.0], "lasth1d": [20.5], "lastp1d": [20.4], "dt": [DAY2]},
        index=["000001"],
    )
    for frame in (df_full_d1, df_full_d2):
        frame.attrs.update(daily_open_low_complete=True, daily_open_low_immutable=True, daily_open_low_expected_codes=list(frame.index), daily_open_low_expected_window=1)

    t_d1 = threading.Thread(target=shadow_a._maybe_precompute_daily_open_low, args=(df_full_d1, now_d1), name="D1Worker")
    t_d1.start()
    assert d1_entered.wait(timeout=2.0)

    # D2 在 D1 计算过程中到达并完成
    shadow_a._maybe_precompute_daily_open_low(df_full_d2, now_d2)
    assert shadow_a._daily_open_low_completed_day == DAY2
    assert shadow_a.get_daily_open_low_info("000001", DAY2)["status"] == "ok"

    # 放行 D1：不得覆盖 D2
    d1_release.set()
    t_d1.join(timeout=2.0)
    assert shadow_a._daily_open_low_completed_day == DAY2
    assert shadow_a._daily_open_low_state[0] == DAY2
    assert shadow_a.get_daily_open_low_info("000001", DAY2)["status"] == "ok"
    assert shadow_a.get_daily_open_low_info("000001", DAY1)["status"] == "unknown"
    assert shadow_a._daily_open_low_in_flight == set()

    # 5) 跨日并发交错测试 B：D1 异常退出时，D2 仍在 in_flight 中且不得被 D1 finally 清除
    shadow_b = shadow_module.FusionShadow(root=str(tmp_path / "b"))
    b_d1_entered = threading.Event()
    b_d1_release = threading.Event()
    b_d2_entered = threading.Event()
    b_d2_release = threading.Event()

    def interleaved_rint(x, *args, **kwargs):
        tname = threading.current_thread().name
        if tname == "D1FailWorker":
            b_d1_entered.set()
            b_d1_release.wait(timeout=3.0)
            raise RuntimeError("simulated D1 failure")
        if tname == "D2WaitWorker":
            b_d2_entered.set()
            b_d2_release.wait(timeout=3.0)
        return orig_rint(x, *args, **kwargs)

    monkeypatch.setattr(np, "rint", interleaved_rint)

    tb1 = threading.Thread(target=shadow_b._maybe_precompute_daily_open_low, args=(df_full_d1, now_d1), name="D1FailWorker")
    tb2 = threading.Thread(target=shadow_b._maybe_precompute_daily_open_low, args=(df_full_d2, now_d2), name="D2WaitWorker")
    tb1.start()
    assert b_d1_entered.wait(timeout=2.0)
    tb2.start()
    assert b_d2_entered.wait(timeout=2.0)
    assert {DAY1, DAY2}.issubset(shadow_b._daily_open_low_in_flight)

    # D1 异常退出 -> 仅释放 D1，D2 仍在 in_flight
    b_d1_release.set()
    tb1.join(timeout=2.0)
    assert DAY1 not in shadow_b._daily_open_low_in_flight
    assert DAY2 in shadow_b._daily_open_low_in_flight
    assert shadow_b._daily_open_low_completed_day == ""

    # D2 正常完成
    b_d2_release.set()
    tb2.join(timeout=2.0)
    assert shadow_b._daily_open_low_in_flight == set()
    assert shadow_b._daily_open_low_completed_day == DAY2
    assert shadow_b.get_daily_open_low_info("000001", DAY2)["status"] == "ok"


from ats.fusion.hot_pool import StockSeatState
from ats.fusion.shadow import FusionShadow


def test_history_does_not_combine_live_and_proxy_evidence():
    live, proxy = {}, {}
    base = {"score": 1, "stage": "NONE", "open_approx_low": True, "real_vwap_supported": True}
    record_strength(live, "000001", "2026-11-10", 1, 10, dict(base, open_low_verified=True), "live")
    record_strength(proxy, "000001", "2026-11-10", 2, 10,
                    dict(base, open_low_proxy=True, open_low_vwap_confirmed=True), "minute", True)
    row = merge_day(live["000001"][0], proxy["000001"][0])
    assert row["open_low_proxy"] and not row["open_low_verified"]
    assert row["open_low_intraday_confirmed"] and row["open_low_close_held"]
    state = HotPoolState()
    state.observation_history["000001"] = [row]
    st = StockSeatState(code="000001", trade_date="2026-11-17", seat="TREND_WATCH")
    suffix = state._build_open_low_multiday_suffix(st, "2026-11-17", 10)
    assert "2026-11-10(分钟代理)" in suffix and "昨日" not in suffix


def test_notification_switch_blocks_callback_and_allows_retry(monkeypatch):
    enabled = [False]
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: enabled[0])
    state = HotPoolState()
    sent = []
    state.alert_callback = lambda *args: (sent.append(args), True)[1]
    st = StockSeatState(code="000001", trade_date="2026-11-17", seat="TREND_WATCH")
    alert = {"transition": "OPEN_LOW_VWAP_CONFIRMED", "reason": "test", "trade_date": st.trade_date}
    state._deliver_alert(alert, st)
    assert not sent and alert["notification_delivered"] is False and not state._emitted_alert_keys
    enabled[0] = True
    state._deliver_alert(alert, st)
    assert len(sent) == 1 and alert["notification_delivered"] is True
    assert (st.trade_date, st.code, "OPEN_LOW_VWAP_CONFIRMED", "0") in state._emitted_alert_keys


def test_precompute_rejects_undated_or_mixed_date_frames(monkeypatch):
    from JohnsonUtil import commonTips as cct
    monkeypatch.setattr(cct, "compute_lastdays", 1, raising=False)
    runner = FusionShadow.__new__(FusionShadow)
    now = time.mktime(time.strptime("2026-11-17 10:00:00", "%Y-%m-%d %H:%M:%S"))
    frame = pd.DataFrame({"lasto1d": [10, 10], "lastl1d": [10, 10],
                          "lasth1d": [11, 11], "lastp1d": [11, 11]}, index=["000001", "000002"])
    runner._maybe_precompute_daily_open_low(frame, now)
    assert not getattr(runner, "_daily_open_low_completed_day", "")
    frame["dt"] = ["2026-11-17", "2026-11-16"]
    runner._maybe_precompute_daily_open_low(frame, now)
    assert not getattr(runner, "_daily_open_low_completed_day", "")
    frame["dt"] = "2026-11-17"
    frame.attrs.update(daily_open_low_complete=True, daily_open_low_immutable=True, daily_open_low_expected_codes=list(frame.index), daily_open_low_expected_window=1)
    runner._maybe_precompute_daily_open_low(frame, now)
    assert runner._daily_open_low_completed_day == "2026-11-17"


def test_confirmation_requires_two_frames_from_same_source():
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.notifications_enabled = False
    state.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY1, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))
    t = _ts(DAY2, "09:40:00")
    proxy = _live_quote(t, open_low_verified=False, open_low_proxy=True)
    state.step_frame(DAY2, t, {"000001": proxy}, lambda c, d: DAILY_OK, source="minute_proxy")
    state.step_frame(DAY2, t + 40, {"000001": _live_quote(t + 40)}, lambda c, d: DAILY_OK, source="live")
    assert not state.seats["000001"].evidence["open_low_vwap_confirmed"]
    assert not state.observation_history["000001"][-1]["open_low_verified"]
    restored = HotPoolState.from_dict(state.to_dict())
    restored.notifications_enabled = False
    restored.step_frame(DAY2, t + 80, {"000001": _live_quote(t + 80)}, lambda c, d: DAILY_OK, source="live")
    assert restored.seats["000001"].evidence["open_low_vwap_confirmed"]
    assert restored.observation_history["000001"][-1]["open_low_verified"]


def test_automatic_retry_deduplicates_pending_alerts(monkeypatch):
    import copy
    import ats.fusion.hot_pool as hp_module
    monkeypatch.setattr(hp_module, "_is_running_pytest", lambda: False)
    enabled = [False]
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: enabled[0])
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY1, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))
    sent = []
    state.alert_callback = lambda *args: (sent.append(args), True)[1]
    t = _ts(DAY2, "09:40:00")
    for dt in (0, 40, 80):
        state.step_frame(DAY2, t + dt, {"000001": _live_quote(t + dt)}, lambda c, d: DAILY_OK)
    pending = [a for a in state.alerts_log if a.get("transition") == "OPEN_LOW_VWAP_CONFIRMED"]
    assert len(pending) == 1 and not sent
    pending[0]["notification_retry_after"] = 0
    state.alerts_log.append(copy.deepcopy(pending[0]))  # 兼容旧快照中已有多条待投递
    state = HotPoolState.from_dict(state.to_dict())
    state.alert_callback = lambda *args: (sent.append(args), True)[1]
    enabled[0] = True
    state.step_frame(DAY2, t + 120, {"000001": _live_quote(t + 120)}, lambda c, d: DAILY_OK)
    assert len(sent) == 1
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") in state._emitted_alert_keys
    assert any(a.get("notification_suppressed") == "already_delivered" for a in state.alerts_log)


def test_retry_suppresses_expired_shape_and_keeps_merged_transition(monkeypatch):
    import ats.fusion.hot_pool as hp_module
    monkeypatch.setattr(hp_module, "_is_running_pytest", lambda: False)
    enabled = [False]
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: enabled[0])
    state = HotPoolState(
        config=HotPoolCalibratedConfig(notify_seat_transitions=True),
        sector_engine=_make_sector_engine(["000001"]),
    )
    state.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY1, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))
    sent = []
    state.alert_callback = lambda *args: (sent.append(args), True)[1]
    t = _ts(DAY2, "09:40:00")
    for dt in (0, 40):
        state.step_frame(DAY2, t + dt, {"000001": _live_quote(t + dt)}, lambda c, d: DAILY_OK)
    alert = next(a for a in state.alerts_log if a.get("transition") == "OPEN_LOW_VWAP_CONFIRMED")
    alert["notification_retry_after"] = 0
    enabled[0] = True
    state.step_frame(DAY2, t + 80, {"000001": _live_quote(t + 80, low_px=9.80)}, lambda c, d: DAILY_OK)
    assert not sent and alert["notification_suppressed"] == "signal_no_longer_current"

    st = state.seats["000001"]
    state._emitted_alert_keys.add((DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0"))
    merged = {"transition": "PROMOTED_TO_TREND", "reason": "independent_structure_open_low",
              "trade_date": DAY2, "merged_open_low_vwap": True, "open_low_multiday_suffix": "测试形态"}
    state._deliver_alert(merged, st)
    assert len(sent) == 1 and "测试形态" not in sent[0][2]
    assert merged["reason"] == "independent_structure"


def test_history_close_keeps_full_quote_source_and_legacy_is_unknown():
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.notifications_enabled = False
    state.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY1, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))
    t = _ts(DAY2, "14:58:00")
    for dt, feed in ((0, "A"), (40, "A"), (120, "B")):
        state.step_frame(DAY2, t + dt, {"000001": _live_quote(t + dt, source=feed)}, lambda c, d: DAILY_OK, source="live_snapshot")
    row = state.observation_history["000001"][-1]
    assert row["open_low_verified"] and row["open_low_intraday_confirmed"]
    assert row["open_low_close_held"] is None
    assert len(row["open_low_by_quality"]) == 2
    restored = HotPoolState.from_dict(state.to_dict())
    assert restored.observation_history["000001"][-1]["open_low_close_held"] is None
    legacy = dict(row, open_low_close_held=True, open_low_by_quality={"verified:live_snapshot": {"confirmed": True, "close_held": True}})
    restored.observation_history["000001"] = [legacy]
    st = restored.seats["000001"]
    assert "守住分时均价" not in restored._build_open_low_multiday_suffix(st, "2026-11-18", t + 200)
    summary = open_low_days_summary([legacy], [DAY2], current_day="2026-11-18")
    assert summary["verified_close_days"] == 0


def test_pending_shape_seat_change_and_merged_expiry(monkeypatch):
    import ats.fusion.hot_pool as hp_module
    monkeypatch.setattr(hp_module, "_is_running_pytest", lambda: False)
    enabled = [False]
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: enabled[0])
    state = HotPoolState(sector_engine=_make_sector_engine(["000001"]))
    state.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY1, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))
    sent = []
    state.alert_callback = lambda *args: (sent.append(args), True)[1]
    t = _ts(DAY2, "09:40:00")
    for dt in (0, 40):
        state.step_frame(DAY2, t + dt, {"000001": _live_quote(t + dt)}, lambda c, d: DAILY_OK)
    pending = next(a for a in state.alerts_log if a.get("transition") == "OPEN_LOW_VWAP_CONFIRMED")
    pending["seat"] = "BOTTOM_WATCH"  # 上一席位的待投递记录
    pending["notification_retry_after"] = 0
    enabled[0] = True
    state.step_frame(DAY2, t + 80, {"000001": _live_quote(t + 80)}, lambda c, d: DAILY_OK)
    assert len(sent) == 1 and pending["notification_suppressed"] == "seat_changed"

    state2 = HotPoolState(
        config=HotPoolCalibratedConfig(notify_seat_transitions=True),
        sector_engine=_make_sector_engine(["000001"]),
    )
    state2.carry_from_previous_day(DAY2, {"000001": StockSeatState(code="000001", trade_date=DAY1, seat="TREND_WATCH")}, _ts(DAY2, "09:25:00"))
    state2.alert_callback = lambda *args: (sent.append(args), True)[1]
    state2.step_frame(DAY2, t, {"000001": _live_quote(t)}, lambda c, d: DAILY_OK)
    st = state2.seats["000001"]
    enabled[0] = False
    state2._emit_alert("PROMOTED_TO_TREND", st, t, "independent_structure_open_low", 10,
                       extra_fields={"merged_open_low_vwap": True, "open_low_multiday_suffix": "测试形态"})
    merged = state2.alerts_log[-1]
    merged["notification_retry_after"] = 0
    enabled[0] = True
    state2.step_frame(DAY2, t + 40, {"000001": _live_quote(t + 40, low_px=9.80)}, lambda c, d: DAILY_OK)
    assert len(sent) == 2 and "测试形态" not in sent[-1][2]
    assert merged["reason"] == "independent_structure"
    assert (DAY2, "000001", "OPEN_LOW_VWAP_CONFIRMED", "0") not in state2._emitted_alert_keys


def test_completed_precompute_does_not_scan_dates():
    class Frame:
        empty = False
        columns = ["dt"]
        index = ["000001"]
        attrs = {}
        def __getitem__(self, key):
            raise AssertionError("completed day must not scan the frame")
    shadow = FusionShadow.__new__(FusionShadow)
    shadow._daily_open_low_completed_day = DAY2
    shadow._maybe_precompute_daily_open_low(Frame(), _ts(DAY2, "10:00:00"))


def test_partial_daily_frames_update_without_claiming_complete(monkeypatch):
    from JohnsonUtil import commonTips as cct
    monkeypatch.setattr(cct, "compute_lastdays", 1, raising=False)
    shadow = FusionShadow.__new__(FusionShadow)
    t = _ts(DAY2, "10:00:00")
    row = {"dt": DAY2, "lasto1d": 10.0, "lastl1d": 10.0, "lasth1d": 10.5, "lastp1d": 10.2}
    first = pd.DataFrame([row], index=["000001"])
    shadow._maybe_precompute_daily_open_low(first, t)
    assert shadow._daily_open_low_completed_day == ""
    assert shadow.get_daily_open_low_info("000001", DAY2)["status"] == "ok"
    assert shadow.get_daily_open_low_info("000001", DAY2)["prev1_bullish"] is True
    first.loc["000001", "lastp1d"] = 9.9
    shadow._maybe_precompute_daily_open_low(first, t + 0.5)
    assert shadow.get_daily_open_low_info("000001", DAY2)["prev1_bullish"] is False
    first.loc["000001", "lastp1d"] = np.nan
    shadow._maybe_precompute_daily_open_low(first, t + 0.6)
    assert shadow.get_daily_open_low_info("000001", DAY2)["status"] == "unknown"
    second = pd.DataFrame([row, row], index=["000001", "000002"])
    shadow._maybe_precompute_daily_open_low(second, t + 1)
    assert shadow._daily_open_low_completed_day == ""
    assert shadow.get_daily_open_low_info("000002", DAY2)["status"] == "ok"
    second.attrs.update(daily_open_low_complete=True, daily_open_low_immutable=True, daily_open_low_expected_codes=["000001", "000002", "000003"], daily_open_low_expected_window=1)
    shadow._maybe_precompute_daily_open_low(second, t + 2)
    assert shadow._daily_open_low_completed_day == ""
    second.attrs["daily_open_low_expected_codes"] = list(second.index)
    second.attrs.pop("daily_open_low_immutable")
    shadow._maybe_precompute_daily_open_low(second, t + 2.5)
    assert shadow._daily_open_low_completed_day == ""
    second.attrs["daily_open_low_immutable"] = True
    monkeypatch.setattr(cct, "compute_lastdays", 2, raising=False)
    shadow._maybe_precompute_daily_open_low(second, t + 3)
    assert shadow._daily_open_low_completed_day == ""
    monkeypatch.setattr(cct, "compute_lastdays", 1, raising=False)
    shadow._maybe_precompute_daily_open_low(second, t + 4)
    assert shadow._daily_open_low_completed_day == DAY2


def test_unknown_callback_is_not_claimed_delivered_or_repeated(monkeypatch):
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: True)
    state = HotPoolState()
    calls = []
    state.alert_callback = lambda *args: calls.append(args)  # 旧接口没有接收回执
    st = StockSeatState(code="000001", trade_date=DAY2, seat="TREND_WATCH")
    alert = {"transition": "OPEN_LOW_VWAP_CONFIRMED", "reason": "test", "trade_date": DAY2}
    state._deliver_alert(alert, st)
    state._deliver_alert(alert, st)
    assert len(calls) == 1 and not state._emitted_alert_keys
    assert alert["notification_delivery_state"] == "unknown"
    assert alert["notification_delivered"] is False
    assert alert["notification_unknown_attempts"] == 2
    assert alert["notification_retry_after"] >= time.time() + 55
    restored = HotPoolState.from_dict(state.to_dict())
    restored.alert_callback = lambda *args: calls.append(args)
    replacement = {"transition": "OPEN_LOW_VWAP_CONFIRMED", "reason": "test", "trade_date": DAY2}
    restored._deliver_alert(replacement, st)
    assert len(calls) == 1 and replacement["notification_delivery_state"] == "unknown"


def test_tk_callback_acknowledges_queue_acceptance():
    import ast
    import queue
    from pathlib import Path
    from sys_utils import get_app_root
    path = Path(get_app_root()) / "instock_MonitorTK.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "StockMonitorApp")
    method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "_safe_on_voice_alert")
    ns = {"MAX_ALERT_POPUP_QUEUE": 10}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), ns)
    owner = SimpleNamespace(_is_closing=True)
    assert ns["_safe_on_voice_alert"](owner, "000001", "name", "msg") is False
    owner = SimpleNamespace(_is_closing=False, _normalize_alert_code=lambda code: code,
        _voice_popup_lock=threading.Lock(), _voice_popup_pending={}, _voice_popup_drain_scheduled=False,
        tk_dispatch_queue=queue.Queue(), _drain_voice_alert_popups=lambda: None)
    assert ns["_safe_on_voice_alert"](owner, "000001", "name", "msg") is True
    assert owner.tk_dispatch_queue.qsize() == 1 and "000001" in owner._voice_popup_pending
    assert ns["_safe_on_voice_alert"](owner, "000002", "name", "msg") is True
    assert owner.tk_dispatch_queue.qsize() == 1 and "000002" in owner._voice_popup_pending


def test_pending_index_matches_existing_scan_for_duplicates():
    from collections import Counter
    from ats.fusion.hot_pool import _pending_open_low_key
    alerts = [
        {"trade_date": DAY2, "code": "000001", "seat": "TREND_WATCH", "transition": "OPEN_LOW_VWAP_CONFIRMED", "notification_delivered": False},
        {"trade_date": DAY2, "code": "000001", "seat": "TREND_WATCH", "transition": "OPEN_LOW_VWAP_CONFIRMED", "notification_delivered": False},
        {"trade_date": DAY2, "code": "000002", "seat": "BOTTOM_WATCH", "transition": "OPEN_LOW_VWAP_CONFIRMED", "notification_delivered": True},
    ]
    index = Counter(key for alert in alerts if (key := _pending_open_low_key(alert)) is not None)
    for code, seat in (("000001", "TREND_WATCH"), ("000002", "BOTTOM_WATCH"), ("000003", "CORE_LEADER")):
        old = any(a.get("trade_date") == DAY2 and a.get("code") == code and a.get("transition") == "OPEN_LOW_VWAP_CONFIRMED"
                  and a.get("seat") == seat and a.get("notification_delivered") is False for a in alerts)
        assert bool(index.get((DAY2, code, seat), 0)) == old
    index[_pending_open_low_key(alerts[0])] -= 1
    assert index[(DAY2, "000001", "TREND_WATCH")] == 1


def test_emit_reports_actual_trimmed_alerts():
    state = HotPoolState()
    state.notifications_enabled = False
    state.alerts_log = [{"code": str(i)} for i in range(300)]
    st = StockSeatState(code="000001", trade_date=DAY2, seat="TREND_WATCH")
    alert, evicted = state._emit_alert("OPEN_LOW_VWAP_CONFIRMED", st, _ts(DAY2, "10:00:00"), "test", 10.0)
    assert alert is state.alerts_log[-1]
    assert len(evicted) == 50 and evicted[0]["code"] == "0"
    assert len(state.alerts_log) == 251 and state.alerts_log[0]["code"] == "50"


def test_daily_broadcast_excludes_today_from_completed_daily_counts():
    state = HotPoolState()
    st = StockSeatState(code="000001", trade_date=DAY2, seat="TREND_WATCH")
    st.evidence = {"open_low_vwap_confirmed": True, "daily_open_low": {
        "status": "ok", "trade_date": DAY2, "total_k": 5, "bullish_days": 1, "rising_days": 1}}
    text = state._build_open_low_multiday_suffix(st, DAY2, _ts(DAY2, "10:00:00"))
    assert "截至上一交易日近5日日线光脚阳线1次" in text
    assert "日线光脚阳线2次" not in text
