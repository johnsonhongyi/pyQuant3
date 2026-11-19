# -*- coding: utf-8 -*-
"""
tests/test_sbc_period_switch_realtime_cache.py
回归验证 SBC 3日/5日/10日 分时切换与盘中共享实时缓存保护：
1. 盘中连续交易时段，set_multi_day_df 禁止将不含今日的降级历史写入今日缓存；peek_multi_day_df 优先命中含今日实时数据的帧
2. 盘中短暂拉取失败或未返回今日分钟线时，fetch_multi_day_intraday_bars 保留已有今日增量缓存而不倒退成昨日收盘
3. 切换 3d / 5d / 10d / 1m 时，set_period_mode 立即复用共享缓存呈现今日实时预览（正确重算多日 VWAP 与今开价）
4. 同标的同周期后台定时 tick (is_timer_tick=True) 不再废除正在进行的切周期加载，已完成结果先渲染再处理 pending
5. _apply_chart_payload 禁止盘中不含今日的降级帧覆盖画布上已有的今日实盘走势
"""

import os
import sys
import time
import threading
from datetime import datetime as RealDateTime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
from PyQt6.QtWidgets import QApplication

_CUR_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJ_ROOT = os.path.dirname(_CUR_DIR)
if _PROJ_ROOT not in sys.path:
    sys.path.insert(0, _PROJ_ROOT)

import ats.tdx_realtime_fetcher as tdx
from ats.new_stock_fetcher import NewStockFetcher
from ats.tdx_realtime_fetcher import TDXGlobalCachePool, TDXRealtimeFetcher
from ats.ui import intraday_strategy_dialog as sbc
from ats.ui.intraday_strategy_dialog import SBCIntradayChartDialog


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_session_rows(days_list, base_price=10.0):
    rows = []
    for d_idx, day in enumerate(days_list):
        minutes = (
            pd.date_range(f"{day} 09:30", periods=121, freq="min").tolist()
            + pd.date_range(f"{day} 13:00", periods=121, freq="min").tolist()
        )
        for m_idx, stamp in enumerate(minutes):
            p = round(base_price + d_idx * 0.1 + (m_idx % 5) * 0.01, 2)
            rows.append({
                "datetime": stamp.strftime("%Y-%m-%d %H:%M"),
                "open": p,
                "close": p,
                "high": round(p + 0.05, 2),
                "low": round(p - 0.05, 2),
                "vol": 100.0,
                "amount": round(p * 100.0, 2),
            })
    return rows


def _setup_trading_fetcher(monkeypatch, tmp_path):
    class Clock(RealDateTime):
        current = RealDateTime.fromisoformat("2026-10-08 10:03:00")

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(tdx, "datetime", Clock)
    monkeypatch.setattr(sbc, "datetime", Clock)
    monkeypatch.setattr(TDXGlobalCachePool, "is_trading_day", classmethod(lambda cls, day=None: True))
    monkeypatch.setattr(TDXGlobalCachePool, "_get_ramdisk_cache_path", lambda self: str(tmp_path / "history.cache"))
    monkeypatch.setattr(NewStockFetcher, "_instance", SimpleNamespace(_cached_ipo_dict={}))

    pool = TDXGlobalCachePool()
    monkeypatch.setattr(pool, "checkpoint_history_seed", MagicMock())
    fetcher = TDXRealtimeFetcher.__new__(TDXRealtimeFetcher)
    fetcher.cache_pool = pool
    fetcher._conn_lock = threading.RLock()
    fetcher._is_connected = True
    fetcher.get_circulation_shares = lambda code: 10000000

    hist_dates = pd.bdate_range("2026-09-24", periods=9).strftime("%Y-%m-%d").tolist()
    rows = _make_session_rows(hist_dates, base_price=10.0)
    # 今日早盘 09:30 ~ 10:03
    for m_idx, stamp in enumerate(pd.date_range("2026-10-08 09:30", periods=34, freq="min")):
        p = round(10.39 - m_idx * 0.01, 2)
        rows.append({
            "datetime": stamp.strftime("%Y-%m-%d %H:%M"),
            "open": 10.39 if m_idx == 0 else p,
            "close": p,
            "high": 10.39 if m_idx == 0 else round(p + 0.02, 2),
            "low": round(p - 0.02, 2),
            "vol": 200.0,
            "amount": round(p * 200.0, 2),
        })

    api = MagicMock()

    def page(category, market, code, start, count):
        end = len(rows) - start
        return rows[max(0, end - count):max(0, end)]

    api.get_security_bars.side_effect = page
    fetcher.api = api
    return fetcher, pool, Clock, rows


def test_peek_prefers_live_today_and_set_multi_day_df_rejects_todayless_poison(monkeypatch, tmp_path):
    fetcher, pool, clock, _ = _setup_trading_fetcher(monkeypatch, tmp_path)
    live_10d = fetcher.fetch_multi_day_intraday_bars("600104", 10)
    assert "2026-10-08" in set(live_10d["date"].astype(str))

    # 构造一份不含今日的 9 日历史帧（条数多于 5 日，但缺少今日）
    stale_hist = live_10d[live_10d["date"].astype(str) < "2026-10-08"].copy()
    pool.set_multi_day_df("600104", 10, stale_hist)
    # 盘中不得把无今日数据的历史帧写入 _multi_day_df_cache 冒充今日缓存
    assert ("600104", 10) not in pool._multi_day_df_cache or "2026-10-08" in set(
        pool._multi_day_df_cache[("600104", 10)][0]["date"].astype(str)
    )

    # 即使 _multi_day_df_cache 中意外混入了长条数但缺今日的旧帧，peek 也必须优先命中含今日的实时帧
    pool._multi_day_df_cache[("600104", 9)] = (stale_hist, time.time(), "2026-10-08")
    for horizon in (3, 5, 10):
        peeked = pool.peek_multi_day_df("600104", horizon)
        assert peeked is not None
        assert "2026-10-08" in set(peeked["date"].astype(str))
        assert peeked["date"].nunique() == horizon


def test_transient_tdx_miss_preserves_today_incremental_for_10d_5d_3d(monkeypatch, tmp_path):
    fetcher, pool, clock, rows = _setup_trading_fetcher(monkeypatch, tmp_path)
    first_10d = fetcher.fetch_multi_day_intraday_bars("600104", 10)
    assert "2026-10-08" in set(first_10d["date"].astype(str))

    # 让 TTL 过期，并模拟 TDX 临时断连 / 未返回今日数据
    pool._incremental_intraday_pool[("600104", 10)]["updated_at"] = time.time() - 60.0
    fetcher.api.get_security_bars.side_effect = lambda *a, **kw: [
        r for r in rows if not r["datetime"].startswith("2026-10-08")
    ]

    for horizon in (10, 5, 3):
        res = fetcher.fetch_multi_day_intraday_bars("600104", horizon)
        assert not res.empty
        assert "2026-10-08" in set(res["date"].astype(str))
        assert res["date"].nunique() == horizon


def test_set_period_mode_renders_shared_today_preview_immediately(qapp, monkeypatch, tmp_path):
    fetcher, pool, clock, _ = _setup_trading_fetcher(monkeypatch, tmp_path)
    fetcher.fetch_multi_day_intraday_bars("600104", 10)
    monkeypatch.setattr(TDXGlobalCachePool, "_instance", pool)
    monkeypatch.setattr(sbc.TDXGlobalCachePool, "_instance", pool)

    dlg = SBCIntradayChartDialog(None, code="600104")
    dlg._dispatcher_enabled = False
    try:
        # 禁止后台异步拉取完成，纯验证切周期瞬间（0ms）的共享缓存直出能力
        dlg.reload_chart = MagicMock()
        for target_mode, exp_days in (("5d", 5), ("3d", 3), ("10d", 10), ("1m", 1)):
            dlg.set_period_mode(target_mode, reload=True, save=False)
            df_now = getattr(dlg.canvas, "df_intraday", None)
            assert df_now is not None and not df_now.empty
            assert "2026-10-08" in set(df_now["date"].astype(str))
            assert df_now["date"].nunique() == exp_days
            assert getattr(dlg, "_cur_op", 0.0) == pytest.approx(10.39, abs=1e-4)
    finally:
        dlg.close()


def test_timer_tick_does_not_cancel_inflight_manual_period_switch(qapp):
    dlg = SBCIntradayChartDialog(None, code="600104")
    dlg._dispatcher_enabled = False
    try:
        dlg._current_period_mode = "5d"
        dlg.async_load_enabled = True
        dlg.isVisible = lambda: True
        dlg._apply_chart_payload = MagicMock()

        starts = []

        class DeferredThread:
            def __init__(self, target, **kwargs):
                starts.append(target)

            def start(self):
                pass

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("ats.ui.intraday_strategy_dialog.threading.Thread", DeferredThread)
            # 1. 手动切周期发起加载
            dlg.reload_chart(is_timer_tick=False)
            epoch_manual = dlg._load_epoch
            assert dlg._load_inflight is True
            assert len(starts) == 1

            # 2. 后台分发器在加载未结束前推送定时 tick (同代码同周期)
            dlg.reload_chart(is_timer_tick=True, preloaded={"snapshot": {"price": 10.14}})
            # 不得自增 _load_epoch 导致手动切周期请求被作废
            assert dlg._load_epoch == epoch_manual
            assert dlg._pending_load is not None

            # 3. 手动请求完成后，先应用手动结果，再继续消化 pending
            completed_payload = {
                "code": "600104",
                "mode": "5d",
                "is_cancelled": False,
                "is_timer_tick": False,
                "data_fp": ("fp-5d-done",),
            }
            dlg._on_async_chart_data_arrived(epoch_manual, "600104", "5d", completed_payload)
            assert dlg._apply_chart_payload.call_count == 1
            assert dlg._apply_chart_payload.call_args[0][0]["data_fp"] == ("fp-5d-done",)
            assert len(starts) == 2
    finally:
        dlg.close()


def test_apply_chart_payload_keeps_live_today_when_stale_frame_arrives(qapp, monkeypatch):
    class Clock(RealDateTime):
        current = RealDateTime.fromisoformat("2026-10-08 10:03:00")

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(sbc, "datetime", Clock)
    monkeypatch.setattr(TDXGlobalCachePool, "has_continuous_session", classmethod(lambda cls, dt=None: True))

    dlg = SBCIntradayChartDialog(None, code="600104")
    dlg._dispatcher_enabled = False
    try:
        live_df = pd.DataFrame(
            {"date": ["2026-10-07", "2026-10-08"], "close": [10.32, 10.14], "open": [10.30, 10.39],
             "high": [10.35, 10.39], "low": [10.20, 10.12], "vwap": [10.28, 10.22], "vol": [100.0, 200.0]},
            index=["10-07 15:00", "10-08 10:03"],
        )
        dlg.canvas.code = "600104"
        dlg.canvas.set_data(live_df, 10.39, 10.22, 10.39, 10.12, period_mode="10d")

        stale_df = live_df.iloc[:1].copy()
        dlg._apply_chart_payload({
            "code": "600104",
            "mode": "10d",
            "op": 10.30,
            "p": 10.32,
            "vw": 10.28,
            "hi": 10.35,
            "lo": 10.20,
            "df_target": stale_df,
            "sigs": [],
            "data_fp": ("stale",),
        })
        assert "2026-10-08" in set(dlg.canvas.df_intraday["date"].astype(str))
        assert "保留当前实盘行情" in dlg.lbl_info.text()
    finally:
        dlg.close()
