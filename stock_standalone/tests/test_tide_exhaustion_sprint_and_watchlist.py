# -*- coding: utf-8 -*-
"""专项测试：超跌反攻（下跌动能衰竭 + 五重穿透 + 3V压力门禁）与 TDX 自选赛马指标。"""

from datetime import datetime
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest


def test_sector_map_fills_orphan_stock_even_when_h5_ok(monkeypatch):
    from ats.fusion import sector as sec_mod
    from ats.fusion import tdx_sector_roster as roster_mod

    fake_df = pd.DataFrame(
        {"hangye": ["通信-通信设备-通信设备Ⅲ", "未分类"]},
        index=["002491", "688635"],
    )
    monkeypatch.setattr(sec_mod, "read_last_df_table", lambda *a, **kw: fake_df)
    monkeypatch.setattr(
        roster_mod,
        "load_local_tdx_industry_map",
        lambda *a, **kw: {"002491": "通信设备", "688635": "通信设备", "688999": "半导体"},
    )

    smap = sec_mod.SectorMap(path="dummy.h5")
    assert smap.ok is True
    # 已有有效二级行业不被覆盖
    assert smap.get("002491") == "通信-通信设备"
    # 未分类/缺失的次新孤儿股自动补全
    assert smap.get("688635") == "通信设备"
    assert smap.get("688999") == "半导体"


def _make_synthetic_frame(n_slots=20):
    codes = ("688766", "002579", "601869")
    names = ("普冉股份", "中京电子", "长飞光纤")
    sectors = ("半导体", "元器件", "通信设备")
    n_stk = len(codes)

    prices = np.zeros((n_slots, n_stk), dtype=np.float32)
    pct = np.zeros((n_slots, n_stk), dtype=np.float32)
    vb = np.zeros((n_slots, n_stk), dtype=np.float32)
    vr = np.ones((n_slots, n_stk), dtype=np.float32)

    prev_close = np.array([159.88, 12.67, 208.89], dtype=np.float32)
    prev_high = np.array([169.93, 13.47, 219.10], dtype=np.float32)
    prev_low = np.array([159.00, 12.63, 207.39], dtype=np.float32)
    vwap_3d = np.array([166.13, 13.37, 218.03], dtype=np.float32)
    vwap_5d = np.array([174.28, 13.99, 226.68], dtype=np.float32)
    vwap_10d = np.array([186.00, 14.66, 240.84], dtype=np.float32)

    # 688766: 冲高到 167.98 突破 3V(166.13) 后回落到 164.80 -> 必须触发 3V遇阻·禁追
    prices[:, 0] = 160.5
    prices[10, 0] = 167.98
    prices[15:, 0] = 164.80
    pct[:, 0] = (prices[:, 0] / prev_close[0] - 1.0) * 100.0
    vb[:, 0] = 1.2
    vr[:, 0] = 1.6

    # 002579: 开高 12.80，突破至 13.65 放量站稳 3V(13.37) 且距 5V(13.99) 约 2.5%+ -> 放量破3V
    prices[:, 1] = 12.75
    prices[12:, 1] = 13.72
    prices[15:, 1] = 13.62
    pct[:, 1] = (prices[:, 1] / prev_close[1] - 1.0) * 100.0
    vb[:, 1] = 2.5
    vr[:, 1] = 2.8

    # 601869: 冲破 5V(226.68) 到 229.78 后回落至 223.32 -> 触发 遇阻5V
    prices[:, 2] = 210.0
    prices[12, 2] = 229.78
    prices[15:, 2] = 223.32
    pct[:, 2] = (prices[:, 2] / prev_close[2] - 1.0) * 100.0
    vb[:, 2] = 1.5
    vr[:, 2] = 2.5

    return {
        "day": "2026-12-28",
        "latest": n_slots - 1,
        "minutes": np.arange(570, 570 + n_slots, dtype=np.int32),
        "codes": codes,
        "names": names,
        "sectors": sectors,
        "sizes": np.array([10, 10, 10], dtype=np.int32),
        "stock_ids": np.array([0, 1, 2], dtype=np.int32),
        "sector_ids": np.array([0, 1, 2], dtype=np.int32),
        "prices": prices,
        "day_pct_stock": pct,
        "vwap_bias_stock": vb,
        "stock_vol_ratio": vr,
        "prev_close": prev_close,
        "prev_high": prev_high,
        "prev_low": prev_low,
        "vwap_3d": vwap_3d,
        "vwap_5d": vwap_5d,
        "vwap_10d": vwap_10d,
        "day_open": np.array([160.5, 12.68, 208.88], dtype=np.float32),
    }


def test_exhaustion_sprint_3v_resist_and_5v_resist():
    from ats.fusion.tide_exhaustion_sprint import (
        STAGE_3V_BREAK_ACCEL,
        STAGE_3V_RESIST,
        STAGE_PRESSURE_RESIST,
        build_exhaustion_matrix,
        compute_exhaustion_sprint_slot,
    )

    frame = _make_synthetic_frame(20)
    ctx = build_exhaustion_matrix(
        "2026-12-28", frame["codes"], frame=frame, names=frame["names"], load_local_day=False
    )
    # 注入 10V 验证 5V/10V 逻辑
    ctx.vwap_10d[:] = frame["vwap_10d"]
    res = compute_exhaustion_sprint_slot(frame, 19, ctx, limit=20)
    smap = res["stage_map"]

    # 普冉股份: 冲 3V(166.13) 回落至 164.80 -> 强制 3V遇阻·禁追 且不可买
    assert smap["688766"]["stage"] == STAGE_3V_RESIST
    assert smap["688766"]["buyable"] is False

    # 长飞光纤: 冲破 5V(226.68) 到 229.78 后回落至 223.32 -> 强制 遇阻5V 且不可买
    assert smap["601869"]["stage"] == STAGE_PRESSURE_RESIST
    assert smap["601869"]["pressure_label"] == "5V"
    assert smap["601869"]["buyable"] is False

    # 中京电子: 放量站稳 3V(13.37) -> 放量破3V 且可买
    assert smap["002579"]["stage"] == STAGE_3V_BREAK_ACCEL
    assert smap["002579"]["buyable"] is True

    # only_actionable=True 时必须剔除遇阻禁追股
    res_buy = compute_exhaustion_sprint_slot(frame, 19, ctx, limit=20, only_actionable=True)
    codes_buy = [r["code"] for r in res_buy["rows"]]
    assert "002579" in codes_buy
    assert "688766" not in codes_buy
    assert "601869" not in codes_buy


def test_broadcaster_exhaustion_channel_is_independent():
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster

    dispatched = []
    fake_notifier = MagicMock()
    fake_notifier.is_voice_enabled.return_value = True
    fake_notifier._notify_queue = []

    def _capture(**kwargs):
        dispatched.append(kwargs)
        return True

    fake_notifier.notify_special_signal.side_effect = _capture

    bc = CatcherBroadcaster(notifier_provider=lambda: fake_notifier, bypass_session_check=True)
    bc.enable_convergence_hub = False
    evts = [
        {
            "kind": "EXHAUSTION_LAUNCH",
            "code": "002491",
            "name": "通鼎互联",
            "sector": "通信设备",
            "broken_cn": "日V·昨收·开高",
            "vol_ratio": 2.4,
            "vwap_3d": 11.92,
            "pressure_label": "3V",
            "pressure_px": 11.92,
            "pressure_gap_pct": 4.6,
            "stop_px": 11.16,
            "vwap_bias": 1.2,
        },
        {
            "kind": "EXHAUSTION_PRESSURE_WARN",
            "code": "688766",
            "name": "普冉股份",
            "sector": "半导体",
            "pressure_label": "3V",
            "pressure_px": 166.13,
            "stop_px": 162.72,
            "vwap_bias": 1.1,
        },
    ]
    sent = bc.process_updates([], [], exhaustion_sprint_events=evts, now=1798426000.0, is_force=True)
    assert len(sent) == 2
    assert all(d["source"] == "潮汐超跌反攻" for d in dispatched)
    assert any("超跌反攻起跑" in d["reason"] and "防守11.16元" in d["reason"] for d in dispatched)
    assert any("严禁追高" in d["reason"] and "3V压力166.13元" in d["reason"] for d in dispatched)
    tel = bc.get_telemetry()
    assert tel["exhaustion_sprint_count"] == 2

    # 同 (code, kind) 在 900s 冷却期内不重复播报
    sent2 = bc.process_updates([], [], exhaustion_sprint_events=evts[:1], now=1798426100.0, is_force=False)
    assert sent2 == []


def test_watchlist_analytics_computes_sprint_and_3v_resist():
    from ats.tdx_watchlist_monitor import WatchlistAnalytics, evaluate_watchlist

    wa = WatchlistAnalytics()
    wa.day = "2026-12-28"
    ctx = {
        "ma5": 168.0, "ma10": 175.0, "ma20": 185.0,
        "ret20d": -12.0, "days_since_high": 15,
        "last_high": 169.93, "last_low": 159.00,
        "prev2_amt": 8.4e8, "prev2_vol": 5.0e6,
        "prev4_amt": 17.8e8, "prev4_vol": 1.0e7,
        "prev9_amt": 38.0e8, "prev9_vol": 2.0e7,
        "vwap_3d_prev": 166.13, "vwap_5d_prev": 174.28, "vwap_10d_prev": 186.00,
        "ret5d": -8.5, "exhaustion_ok": True,
    }
    row_resist = {
        "code": "688766", "name": "普冉股份", "source": "TDX", "freshness": "实时",
        "trade_date": "2026-12-28", "price": 164.80, "open": 160.96,
        "high": 167.98, "low": 158.06, "last_close": 159.88,
        "vol": 30870, "amount": 502_193_160.0,  # vol 为手 -> VWAP ≈ 162.68
        "_quote_ts": datetime(2026, 12, 28, 10, 55).timestamp(),
        "tdx_velocity_pct": 0.1,
    }
    wa._enrich_sprint_metrics(row_resist, ctx, datetime(2026, 12, 28, 10, 55))
    assert abs(row_resist["tdx_vwap"] - 162.68) < 0.2
    assert row_resist["tdx_3v_resist"] is True
    assert "3V遇阻" in row_resist["tdx_sprint_stage"]

    # 策略表达式应过滤掉 3V 遇阻股
    ev = evaluate_watchlist(
        [row_resist],
        None,
        "tdx_break_cnt >= 2 and price > tdx_vwap and not tdx_3v_resist",
        live_only=True,
    )
    assert "688766" not in ev.matches


def test_late_day_below_3v_blocked_from_launch():
    from ats.fusion.tide_exhaustion_sprint import (
        STAGE_LAUNCH,
        build_exhaustion_matrix,
        compute_exhaustion_sprint_slot,
    )

    n_slots = 10
    prices = np.full((n_slots, 1), 130.0, dtype=np.float32)
    prices[5:, 0] = 132.20  # 站上开高和昨收，但仍在 3V(138.0) 下方
    prev_close = np.array([130.37], dtype=np.float32)
    pct = (prices / prev_close[0] - 1.0) * 100.0
    vb = np.full((n_slots, 1), 1.0, dtype=np.float32)
    # 14:55 -> minutes = 14*60 + 55 = 895
    frame = {
        "day": "2026-12-25",
        "latest": n_slots - 1,
        "minutes": np.arange(886, 886 + n_slots, dtype=np.int32),
        "codes": ("688525",),
        "names": ("佰维存储",),
        "sectors": ("[行业]半导体",),
        "sizes": np.array([40], dtype=np.int32),
        "stock_ids": np.array([0], dtype=np.int32),
        "sector_ids": np.array([0], dtype=np.int32),
        "prices": prices,
        "day_pct_stock": pct,
        "vwap_bias_stock": vb,
        "stock_vol_ratio": np.full((n_slots, 1), 2.5, dtype=np.float32),
        "prev_close": prev_close,
        "prev_high": np.array([132.56], dtype=np.float32),
        "prev_low": np.array([128.00], dtype=np.float32),
        "vwap_3d": np.array([138.00], dtype=np.float32),
        "vwap_5d": np.array([141.00], dtype=np.float32),
        "day_open": np.array([130.50], dtype=np.float32),
    }
    ctx = build_exhaustion_matrix("2026-12-25", ("688525",), frame=frame, names=("佰维存储",), load_local_day=False)
    res = compute_exhaustion_sprint_slot(frame, n_slots - 1, ctx, limit=10)
    assert res["stage_map"]["688525"]["stage"] != STAGE_LAUNCH
    assert res["stage_map"]["688525"]["buyable"] is False


def test_688525_next_day_weak_open_and_p0_break_exit():
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster
    from ats.fusion.tide_exhaustion_sprint import (
        build_exhaustion_matrix,
        evaluate_next_day_exit_signals,
    )

    n_slots = 12
    prices = np.full((n_slots, 1), 129.17, dtype=np.float32)
    prices[0, 0] = 129.49  # 低开 < 昨收 130.37 * 0.996 (129.85)
    prices[3, 0] = 129.17  # 09:33 仍未收复昨收
    prices[9, 0] = 127.51  # 09:39 跌破昨低 127.80 * 0.998 (127.54)
    prev_close = np.array([130.37], dtype=np.float32)
    pct = (prices / prev_close[0] - 1.0) * 100.0
    vb = np.full((n_slots, 1), -0.5, dtype=np.float32)
    frame = {
        "day": "2026-12-28",
        "latest": n_slots - 1,
        "minutes": np.arange(570, 570 + n_slots, dtype=np.int32),
        "codes": ("688525",),
        "names": ("佰维存储",),
        "prices": prices,
        "day_pct_stock": pct,
        "vwap_bias_stock": vb,
        "day_open": np.array([129.49], dtype=np.float32),
        "prev_close": prev_close,
        "prev_low": np.array([127.80], dtype=np.float32),
        "vwap_3d": np.array([130.48], dtype=np.float32),
    }
    ctx = build_exhaustion_matrix("2026-12-28", ("688525",), frame=frame, names=("佰维存储",), load_local_day=False)
    ev3 = evaluate_next_day_exit_signals(frame, 3, ctx, {"688525"})
    assert len(ev3) == 1 and ev3[0]["kind"] == "NEXT_DAY_WEAK_OPEN"

    ev9 = evaluate_next_day_exit_signals(frame, 9, ctx, {"688525"})
    assert len(ev9) == 1 and ev9[0]["kind"] == "NEXT_DAY_BREAK_EXIT"

    # P0 NEXT_DAY_BREAK_EXIT 必须绕过 15s 节流即时播报
    dispatched = []
    fake_notifier = MagicMock()
    fake_notifier.is_voice_enabled.return_value = True
    fake_notifier._notify_queue = []
    fake_notifier.notify_special_signal.side_effect = lambda **kw: dispatched.append(kw) or True
    bc = CatcherBroadcaster(notifier_provider=lambda: fake_notifier, bypass_session_check=True)
    bc.enable_convergence_hub = False
    bc._last_non_p0_dispatch_ts = 1798426000.0  # 刚播报完普通事件，处于 15s 节流窗内
    sent = bc.process_updates([], [], exhaustion_sprint_events=ev9, now=1798426003.0, is_force=False)
    assert len(sent) == 1
    assert sent[0]["kind"] == "NEXT_DAY_BREAK_EXIT"
    assert "坚决止损" in dispatched[0]["reason"]


def test_exhaustion_matrix_npz_and_cube_builder(tmp_path):
    from types import SimpleNamespace
    from ats.fusion.tide_exhaustion_sprint import ExhaustionMatrix, build_exhaustion_matrix_from_cube

    dates = [f"2026-12-{d:02d}" for d in range(1, 23)]
    n_t, n_s = len(dates), 2
    close = np.tile(np.linspace(110.0, 95.0, n_t, dtype=np.float32)[:, None], (1, n_s))
    high = close + 2.0
    low = close - 2.0
    vol = np.full((n_t, n_s), 1_000_000.0, dtype=np.float64)
    amt = close.astype(np.float64) * vol
    cube = SimpleNamespace(dates=dates, codes=("000001", "688635"), close=close, high=high, low=low, vol=vol, amount=amt)

    mat = build_exhaustion_matrix_from_cube(cube, "2026-12-28")
    assert mat.is_full is True
    assert mat.source_last_date == "2026-12-22"
    assert bool(mat.exhaustion_ok[0]) is True

    out_p = tmp_path / "ex.npz"
    mat.save_npz(out_p)
    loaded = ExhaustionMatrix.load_npz(out_p)
    assert loaded.day == mat.day
    assert loaded.source_last_date == mat.source_last_date
    assert np.allclose(loaded.vwap_3d, mat.vwap_3d, equal_nan=True)
    assert np.allclose(loaded.exhaustion_score, mat.exhaustion_score, equal_nan=True)


def test_broad_concept_filtered_from_top_sectors():
    from ats.fusion.tide_exhaustion_sprint import build_exhaustion_matrix, compute_exhaustion_sprint_slot

    n_slots = 8
    codes = ("688635", "002491")
    prices = np.full((n_slots, 2), 10.0, dtype=np.float32)
    prices[4:, :] = 10.6
    pct = np.zeros((n_slots, 2), dtype=np.float32)
    pct[4:, :] = 6.0
    # 0=[行业]通信设备 (紧凑), 1=机器人概念 (宽基 size=400)
    frame = {
        "day": "2026-12-28",
        "latest": n_slots - 1,
        "minutes": np.arange(570, 570 + n_slots, dtype=np.int32),
        "codes": codes,
        "names": ("长进光子", "通鼎互联"),
        "sectors": ("[行业]通信设备", "机器人概念"),
        "sizes": np.array([35, 400], dtype=np.int32),
        "stock_ids": np.array([0, 0, 1, 1], dtype=np.int32),
        "sector_ids": np.array([0, 1, 0, 1], dtype=np.int32),
        "prices": prices,
        "day_pct_stock": pct,
        "vwap_bias_stock": np.full((n_slots, 2), 2.0, dtype=np.float32),
        "stock_vol_ratio": np.full((n_slots, 2), 3.0, dtype=np.float32),
        "prev_close": np.array([10.0, 10.0], dtype=np.float32),
        "prev_high": np.array([10.5, 10.5], dtype=np.float32),
        "prev_low": np.array([9.8, 9.8], dtype=np.float32),
        "vwap_3d": np.array([11.5, 11.5], dtype=np.float32),
        "vwap_5d": np.array([12.0, 12.0], dtype=np.float32),
        "day_open": np.array([10.0, 10.0], dtype=np.float32),
    }
    ctx = build_exhaustion_matrix("2026-12-28", codes, frame=frame, names=frame["names"], load_local_day=False)
    res = compute_exhaustion_sprint_slot(frame, n_slots - 1, ctx, limit=10)
    top_s = res["summary"]["top_sectors"]
    assert any("[行业]通信设备" in s for s in top_s)
    assert all("机器人概念" not in s for s in top_s)


def test_watchlist_analytics_marks_exit_warn_on_break_low():
    from ats.tdx_watchlist_monitor import WatchlistAnalytics

    wa = WatchlistAnalytics()
    wa.day = "2026-12-28"
    ctx = {
        "last_high": 132.99, "last_low": 127.80,
        "prev2_amt": 2e9, "prev2_vol": 1.5e7,
        "prev4_amt": 4e9, "prev4_vol": 3.0e7,
        "prev9_amt": 9e9, "prev9_vol": 6.5e7,
        "vwap_3d_prev": 130.48, "vwap_5d_prev": 133.52, "vwap_10d_prev": 138.38,
        "ret5d": -7.5, "exhaustion_ok": True,
    }
    row = {
        "code": "688525", "name": "佰维存储", "source": "TDX", "freshness": "实时",
        "trade_date": "2026-12-28", "price": 127.20, "open": 129.49,
        "high": 129.94, "low": 125.16, "last_close": 130.37,
        "vol": 50000, "amount": 640_000_000.0,  # VWAP ≈ 128.00
        "_quote_ts": datetime(2026, 12, 28, 9, 40).timestamp(),
        "tdx_velocity_pct": -1.5,
    }
    wa._enrich_sprint_metrics(row, ctx, datetime(2026, 12, 28, 9, 40))
    assert row["tdx_exit_warn"] is True
    assert "止损" in row["tdx_sprint_stage"]


def test_load_position_blk_codes_supports_all_selected_and_respects_toggle(tmp_path, monkeypatch):
    import json
    import tk_gui_modules.gui_config as gui_cfg
    from ats.fusion import tide_exhaustion_sprint as mod

    blk099 = tmp_path / "099.blk"
    blk090 = tmp_path / "090.blk"
    blk099.write_text("1688525\n", encoding="utf-8")
    blk090.write_text("0002491\n", encoding="utf-8")
    cfg = tmp_path / "window_config.json"
    cfg.write_text(
        json.dumps({
            "tdx_watchlist_selected_paths": [str(blk099), str(blk090)],
            "tdx_watchlist_exit_voice_enabled": True,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(gui_cfg, "WINDOW_CONFIG_FILE", str(cfg))
    mod.invalidate_position_blk_cache()

    codes = mod.load_position_blk_codes()
    assert codes == {"688525", "002491"}
    assert mod.is_watchlist_exit_voice_enabled() is True

    # 关闭播报开关后即时返回空集
    cfg.write_text(
        json.dumps({
            "tdx_watchlist_selected_paths": [str(blk099), str(blk090)],
            "tdx_watchlist_exit_voice_enabled": False,
        }),
        encoding="utf-8",
    )
    mod.invalidate_position_blk_cache()
    assert mod.load_position_blk_codes() == set()
    assert mod.is_watchlist_exit_voice_enabled() is False
    mod.invalidate_position_blk_cache()


def test_watchlist_dialog_exit_voice_toggle_persists_and_emits(monkeypatch):
    import os
    from datetime import date
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QApplication
    from ats.ui import tdx_watchlist_dialog as dlg_mod

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    saved = {}
    monkeypatch.setattr(dlg_mod, "load_config_snapshot", lambda *a, **kw: {})
    monkeypatch.setattr(dlg_mod, "save_config_nodes_async", lambda d, **kw: saved.update(d) or True)
    monkeypatch.setattr(dlg_mod, "setup_header_persistence", lambda *a, **kw: None)

    parent = SimpleNamespace(search_histories={}, last_group="")
    dlg = dlg_mod.TdxWatchlistDialog(parent)
    try:
        # 默认开启
        assert dlg.exit_voice_enabled.isChecked() is True
        calls = []
        dlg._watchlist_broadcaster = SimpleNamespace(
            process_updates=lambda *a, **kw: calls.append(kw.get("exhaustion_sprint_events", ()))
        )
        res = SimpleNamespace(
            nonstocks=False,
            active=True,
            day=date(2026, 12, 28),
            rows=[
                {
                    "code": "688525", "name": "佰维存储", "freshness": "实时",
                    "price": 127.2, "pct": -2.4, "open": 129.49, "last_close": 130.37,
                    "tdx_vwap": 128.0, "tdx_vwap3": 130.48, "tdx_vwap5": 133.52,
                    "tdx_sprint_stage": "🚨破昨低·止损", "watchlist": "持仓股",
                },
                {
                    "code": "002579", "name": "中京电子", "freshness": "实时",
                    "price": 13.6, "pct": 7.3, "open": 12.68, "last_close": 12.67,
                    "tdx_vwap": 13.1, "tdx_vwap3": 13.37, "tdx_vwap5": 13.99,
                    "tdx_sprint_stage": "🔥破3V·距5V+2.9%", "watchlist": "Now090",
                },
            ],
        )
        dlg._emit_watchlist_voice_alerts(res)
        assert len(calls) == 1
        kinds = {e["code"]: e["kind"] for e in calls[0]}
        assert kinds == {"688525": "NEXT_DAY_BREAK_EXIT", "002579": "EXHAUSTION_3V_BREAK"}

        # 同日重复刷新不重复发送
        dlg._emit_watchlist_voice_alerts(res)
        assert len(calls) == 1

        # 关闭开关：持久化且停止播报
        dlg.exit_voice_enabled.setChecked(False)
        app.processEvents()
        assert saved.get("tdx_watchlist_exit_voice_enabled") is False
        dlg._watchlist_broadcast_fired.clear()
        dlg._emit_watchlist_voice_alerts(res)
        assert len(calls) == 1
    finally:
        dlg.close()
        dlg.deleteLater()


def test_convergence_hub_red_defense_allows_core_signals_and_blocks_st():
    from ats.signal_convergence_hub import SignalCandidate, SignalConvergenceHub

    hub = SignalConvergenceHub()
    red_reg = {"regime_light": "RED_DEFENSE"}
    now_ts = 1798434900.0  # 13:15

    # 1. P0 次日破位止损（持仓）必放行
    d_brk = hub.evaluate_and_admit(
        SignalCandidate(
            code="688525", name="佰维存储", source="潮汐超跌反攻", direction="RISK",
            signal_kind="NEXT_DAY_BREAK_EXIT",
            reason="次日不及预期破位止损，佰维存储(688525)，跌破昨低127.80，坚决止损出局控回撤",
            raw_score=96.0, price=127.2, day_pct=-2.4, is_holding=True, risk_level=2, ts=now_ts,
        ),
        regime_snap=red_reg,
    )
    assert d_brk.admit is True

    # 2. 次日不及预期预警（持仓）必放行
    d_wk = hub.evaluate_and_admit(
        SignalCandidate(
            code="688526", name="测试持仓", source="潮汐超跌反攻", direction="RISK",
            signal_kind="NEXT_DAY_WEAK_OPEN",
            reason="次日不及预期预警，低开未收复昨收，趁早盘反抽减仓出局",
            raw_score=92.0, price=10.0, day_pct=-1.2, is_holding=True, risk_level=1, ts=now_ts,
        ),
        regime_snap=red_reg,
    )
    assert d_wk.admit is True

    # 3. 超跌起跑 / 放量破3V 在 RED_DEFENSE 下放行
    d_ex = hub.evaluate_and_admit(
        SignalCandidate(
            code="002491", name="通鼎互联", source="潮汐超跌反攻", direction="BUY",
            signal_kind="EXHAUSTION_LAUNCH",
            reason="超跌反攻起跑，通鼎互联(002491)，通信设备，突破日V·昨收·开高，距3V压力11.92元还有4.6%，防守11.15元",
            raw_score=88.0, price=11.40, day_pct=1.88, vwap_bias_pct=1.2, vol_ratio=2.48, ts=now_ts,
        ),
        regime_snap=red_reg,
    )
    assert d_ex.admit is True

    # 4. V3 钟摆引领冲关（300073 当升科技）在 RED_DEFENSE 下放行
    d_v3 = hub.evaluate_and_admit(
        SignalCandidate(
            code="300073", name="当升科技", source="潮汐钟摆V3", direction="BUY",
            signal_kind="V3_K2_CHARGE",
            reason="钟摆引领冲关，当升科技(300073)，所属紧凑题材[行业]电力设备-电池强度28，涨排前9%均排前5%，聚水2.0倍",
            raw_score=91.0, price=34.25, day_pct=1.87, vol_ratio=2.0, ts=now_ts,
        ),
        regime_snap=red_reg,
    )
    assert d_v3.admit is True

    # 5. 龙头突击光脚反身低吸（600989 宝丰能源）在 RED_DEFENSE 下放行
    d_dg = hub.evaluate_and_admit(
        SignalCandidate(
            code="600989", name="宝丰能源", source="龙头突击", direction="BUY",
            signal_kind="LEADER_ATTACK",
            reason="⚡光脚加速·💎 反身低吸 | 【多日蓄势启动加速】【⚡光脚加速(开盘即最低)】回踩分时均线(21.74)企稳不破",
            raw_score=84.5, price=21.7, day_pct=1.21, is_open_low=True, ts=now_ts,
        ),
        regime_snap=red_reg,
    )
    assert d_dg.admit is True

    # 6. 非持仓 ST 杂毛仍被拦截
    d_st = hub.evaluate_and_admit(
        SignalCandidate(
            code="002691", name="*ST冀凯", source="龙头突击", direction="BUY",
            signal_kind="LEADER_ATTACK",
            reason="🔥 主动扫买 | 主力外盘主动大单扫买 (量比0.7), 均线支撑(+0.6%)",
            raw_score=79.7, price=3.37, day_pct=2.12, ts=now_ts,
        ),
        regime_snap=red_reg,
    )
    assert d_st.admit is False
    # 7. 非回封封死涨停仍被拦截
    d_lu = hub.evaluate_and_admit(
        SignalCandidate(
            code="002579", name="中京电子", source="潮汐捕手", direction="BUY",
            signal_kind="FIRST_CATCH",
            reason="第一时间挖掘，中京电子已涨停封板",
            raw_score=90.0, price=13.94, day_pct=10.02, is_sealed_limit=True, gradient=3, ts=now_ts,
        ),
        regime_snap=red_reg,
    )
    assert d_lu.admit is False and d_lu.decision_code == "SUPPRESS_SEALED"


def test_hdf5_multithread_concurrency_and_lock_safety(tmp_path):
    """验证 HDF5 并发读写均受 _HDF_GLOBAL_LOCK / SafeHDFStore 保护且 cube 可复用构建超跌档案。"""
    import threading
    import pandas as pd
    from JSONData.tdx_hdf5_api import _HDF_GLOBAL_LOCK
    from ats.fusion import daily_position_matrix as dpm_mod
    from ats.fusion import market_ctx as mctx_mod
    from ats.fusion.catcher_alignment import CatcherAlignmentEngine

    # 1. 全局锁同一性校验
    assert dpm_mod._H5_LOCK is _HDF_GLOBAL_LOCK
    assert mctx_mod._H5_LOCK is _HDF_GLOBAL_LOCK

    # 2. 在隔离 tmp_path 创建含 /all_300 的临时 HDF5 日线文件
    h5_path = tmp_path / "tdx_all_df_300.h5"
    dates = pd.bdate_range("2026-12-10", periods=10).strftime("%Y-%m-%d").tolist()
    codes = [f"600{i:03d}" for i in range(1, 21)]
    rows = []
    for c in codes:
        for j, d in enumerate(dates):
            px = 10.0 + j * 0.1
            rows.append((c, d, px, px + 0.2, px - 0.1, px + 0.05, 100000.0, 1000000.0))
    df = pd.DataFrame(rows, columns=["code", "date", "open", "high", "low", "close", "vol", "amount"])
    df = df.set_index(["code", "date"])
    with _HDF_GLOBAL_LOCK:
        with pd.HDFStore(str(h5_path), mode="w") as st:
            st.put("/all_300", df, format="fixed")

    # 3. 6 个线程并发反复读取同一 HDF5（覆盖 SafeHDFStore + _HDF_GLOBAL_LOCK 双路径）
    errors = []
    results = []
    res_lock = threading.Lock()

    def _worker(idx: int):
        try:
            for _ in range(4):
                if idx % 2 == 0:
                    cube = dpm_mod.DailyHistoryCube.from_hdf5(h5_path, max_days=30)
                    with res_lock:
                        results.append(len(cube.codes))
                else:
                    with _HDF_GLOBAL_LOCK:
                        sub = pd.read_hdf(str(h5_path), key="/all_300")
                    with res_lock:
                        results.append(len(sub))
        except Exception as exc:
            with res_lock:
                errors.append(repr(exc))

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)
        assert not t.is_alive(), "并发 HDF5 读取线程发生死锁或超时"

    assert errors == [], f"并发 HDF5 读取报错: {errors}"
    assert len(results) == 24
    assert all(x in (20, 200) for x in results)

    # 4. 验证 _try_build_exhaustion_from_cube 复用同一个 cube 完成建档与 .npz 落盘
    cube = dpm_mod.DailyHistoryCube.from_hdf5(h5_path, max_days=30)
    eng = CatcherAlignmentEngine()
    target_day = "2026-12-28"
    # 与测试 HDF5（2026-12-10 起 10 个工作日，末日 2026-12-23）对齐，验证非 stale 时正常落盘
    eng._expected_prev_trade_day = lambda _d: "2026-12-23"
    npz_out = tmp_path / f"exhaustion_matrix_{target_day}.npz"
    ok = eng._try_build_exhaustion_from_cube(target_day, cube, npz_path_override=npz_out)
    assert ok is True
    assert eng._exhaustion_ctx_day == target_day
    assert eng._exhaustion_ctx is not None and eng._exhaustion_ctx.is_full
    assert npz_out.is_file()
