# -*- coding: utf-8 -*-
"""TDX 自选股语音闭环修复（知晓静音/继续观察）与潮汐「📈主升结构」日线趋势捕手专项测试。"""
from __future__ import annotations

from datetime import date, datetime
import os
from types import SimpleNamespace
import time

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication, QWidget


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_alert_ack_manager_mute_observe_escalation_and_expiry():
    from ats.alert_notifier import AlertAckManager

    mgr = AlertAckManager.reset_for_test()
    events = []
    mgr.add_listener(lambda evt, rec: events.append((evt, rec["code"], rec.get("mode", ""))))
    t0 = time.time()

    # 1. 知晓·今日不报
    mgr.ack_mute_today("688525", name="佰维存储", kind="NEXT_DAY_WEAK_OPEN", source="TDX自选监控", now_ts=t0)
    sup, code, pref = mgr.should_suppress("688525", kind="NEXT_DAY_BREAK_EXIT", price=120.0, day_pct=-5.0, is_risk=True, now_ts=t0 + 10)
    assert sup is True and code == "USER_ACK_MUTED" and pref == ""
    assert mgr.get_status("688525", now_ts=t0 + 10)["label"] == "🔕已确认"
    assert mgr.get_summary_counts(now_ts=t0 + 10) == {"muted": 1, "observing": 0}

    # 2. 恢复播报
    mgr.unmute_today("688525", name="佰维存储", now_ts=t0 + 20)
    sup2, _, _ = mgr.should_suppress("688525", kind="NEXT_DAY_BREAK_EXIT", now_ts=t0 + 25)
    assert sup2 is False

    # 3. 继续观察：10 分钟内同级抑制，严重度升级立即放行
    mgr.set_continue_observe("002491", name="通鼎互联", kind="NEXT_DAY_WEAK_OPEN", price=10.0, day_pct=-1.0, snooze_sec=600.0, is_risk=True, now_ts=t0)
    sup3, code3, _ = mgr.should_suppress("002491", kind="NEXT_DAY_WEAK_OPEN", price=9.95, day_pct=-1.5, is_risk=True, now_ts=t0 + 60)
    assert sup3 is True and code3 == "USER_OBSERVE_SNOOZE"

    sup4, code4, pref4 = mgr.should_suppress("002491", kind="NEXT_DAY_BREAK_EXIT", price=9.90, day_pct=-2.0, is_risk=True, now_ts=t0 + 120)
    assert sup4 is False and code4 == "OBSERVE_ESCALATED" and "异动升级" in pref4

    # 4. 继续观察：跌幅扩大 >= 1.5% 放行
    mgr.set_continue_observe("300308", name="中际旭创", kind="EXHAUSTION_PRESSURE_WARN", price=100.0, day_pct=1.0, snooze_sec=600.0, is_risk=True, now_ts=t0)
    sup5, code5, pref5 = mgr.should_suppress("300308", kind="EXHAUSTION_PRESSURE_WARN", price=98.4, day_pct=-0.6, is_risk=True, now_ts=t0 + 30)
    assert sup5 is False and code5 == "OBSERVE_ESCALATED" and "异动升级" in pref5

    # 5. 继续观察：期满复查提醒
    mgr.set_continue_observe("600036", name="招商银行", kind="EXHAUSTION_LAUNCH", price=35.0, day_pct=1.5, snooze_sec=60.0, is_risk=False, now_ts=t0)
    sup6, code6, pref6 = mgr.should_suppress("600036", kind="EXHAUSTION_LAUNCH", price=35.2, day_pct=2.0, is_risk=False, now_ts=t0 + 65)
    assert sup6 is False and code6 == "OBSERVE_EXPIRED" and "复查提醒" in pref6
    assert any(e[0] == "muted" and e[1] == "688525" for e in events)
    assert any(e[0] == "observing" and e[1] == "002491" for e in events)
    AlertAckManager.reset_for_test()


def test_toast_ack_buttons_and_voice_routing(qapp, monkeypatch):
    import ats.alert_notifier as an_mod
    from ats.alert_notifier import AlertAckManager, InAppToastWidget

    mgr = AlertAckManager.reset_for_test()
    toast = InAppToastWidget(
        "⭐ 黄金特异信号 [TDX自选监控]: 佰维存储 (688525)",
        "【打分】: 96.0分\n【逻辑】: 次日不及预期破位止损",
        code="688525",
        source="TDX自选监控",
        show_ack_actions=True,
        alert_kind="NEXT_DAY_BREAK_EXIT",
        price=127.2,
        day_pct=-2.4,
        stock_name="佰维存储",
    )
    try:
        assert toast.btn_ack_mute is not None
        assert toast.btn_observe is not None
        assert "知晓" in toast.btn_ack_mute.text()
        assert "继续观察" in toast.btn_observe.text()
        toast.btn_ack_mute.click()
        qapp.processEvents()
        assert mgr.get_status("688525")["mode"] == "muted"
    finally:
        toast.close()

    toast2 = InAppToastWidget(
        "⭐ 黄金特异信号 [TDX自选监控]: 通鼎互联 (002491)",
        "【逻辑】: 次日不及预期预警",
        code="002491",
        source="TDX自选监控",
        show_ack_actions=True,
        alert_kind="NEXT_DAY_WEAK_OPEN",
        price=11.4,
        day_pct=-1.0,
        stock_name="通鼎互联",
    )
    try:
        toast2.btn_observe.click()
        qapp.processEvents()
        assert mgr.get_status("002491")["mode"] == "observing"
    finally:
        toast2.close()

    # 验证自选/超跌反攻的“出局”不会误播成“过热未加速出局警报”
    spoken = []
    notifier = an_mod.AlertNotifier.get_instance()
    monkeypatch.setattr(notifier, "is_voice_enabled", lambda: True)
    monkeypatch.setattr(notifier, "is_toast_enabled", lambda: False)
    monkeypatch.setattr(notifier, "_call_speak_text", lambda text, **kw: spoken.append(text))
    notifier._dispatch_current_item(
        {
            "code": "688525",
            "name": "佰维存储",
            "reason": "次日不及预期破位止损，佰维存储(688525)，坚决止损出局控回撤 | 仅供人工观察",
            "score": 96.0,
            "source": "TDX自选监控",
            "win_rate": "次日破位止损",
            "alert_only": True,
            "alert_kind": "NEXT_DAY_BREAK_EXIT",
        },
        99901,
    )
    assert len(spoken) == 1
    assert "过热未加速" not in spoken[0]
    assert "次日不及预期" in spoken[0]
    notifier._is_busy = False
    notifier._current_item = None
    notifier._active_item_token = None
    notifier._active_voice_token = None
    AlertAckManager.reset_for_test()


def test_watchlist_voice_retry_broad_coverage_and_independent_switch(qapp, monkeypatch):
    from ats.alert_notifier import AlertAckManager
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster
    from ats.ui import tdx_watchlist_dialog as dlg_mod

    AlertAckManager.reset_for_test()
    monkeypatch.setattr(dlg_mod, "load_config_snapshot", lambda *a, **kw: {"tdx_watchlist_exit_voice_enabled": True})
    monkeypatch.setattr(dlg_mod, "save_config_nodes_async", lambda *a, **kw: True)
    monkeypatch.setattr("ats.fusion.tide_exhaustion_sprint.is_watchlist_exit_voice_enabled", lambda: True)
    monkeypatch.setattr("ats.ui.market_tide_dialog.is_tide_voice_alert_enabled", lambda: False)

    # 潮汐语音关闭时，TDX自选监控仍独立开启
    assert CatcherBroadcaster._voice_enabled_for("TDX自选监控") is True
    assert CatcherBroadcaster._voice_enabled_for("潮汐捕手") is False

    parent = QWidget()
    dlg = dlg_mod.TdxWatchlistDialog(parent)
    try:
        # 模拟 broadcaster 首轮只发出 1 条，另 1 条被节流未发出
        call_batches = []

        def fake_process_updates(*a, **kw):
            evts = kw.get("exhaustion_sprint_events", ())
            call_batches.append(list(evts))
            if len(call_batches) == 1:
                return [{"code": "688525", "kind": "NEXT_DAY_BREAK_EXIT"}]
            return [{"code": e["code"], "kind": e["kind"]} for e in evts]

        dlg._watchlist_broadcaster = SimpleNamespace(process_updates=fake_process_updates)
        res = SimpleNamespace(
            nonstocks=False,
            active=True,
            day=date(2026, 12, 28),
            rows=[
                {
                    "code": "688525", "name": "佰维存储", "freshness": "实时",
                    "price": 127.2, "pct": -2.4, "open": 129.49, "last_close": 130.37,
                    "tdx_vwap": 128.0, "tdx_vwap3": 130.48, "tdx_vwap5": 133.52,
                    "tdx_sprint_stage": "🚨破昨低·止损", "watchlist": "099.blk",
                },
                {
                    "code": "002579", "name": "中京电子", "freshness": "实时",
                    "price": 13.6, "pct": 7.3, "open": 12.68, "last_close": 12.67,
                    "tdx_vwap": 13.1, "tdx_vwap3": 13.37, "tdx_vwap5": 13.99,
                    "tdx_sprint_stage": "🔥站稳3V", "watchlist": "090.blk",
                },
                {
                    "code": "688766", "name": "普冉股份", "freshness": "实时",
                    "price": 90.0, "pct": 1.2, "open": 89.0, "last_close": 88.9,
                    "tdx_vwap": 89.5, "tdx_vwap3": 90.8, "tdx_vwap5": 92.0,
                    "tdx_sprint_stage": "⚠️3V遇阻·禁追", "watchlist": "090.blk",
                },
            ],
        )
        dlg._emit_watchlist_voice_alerts(res)
        assert len(call_batches) == 1
        assert len(call_batches[0]) == 3
        assert all(e["source"] == "TDX自选监控" for e in call_batches[0])
        # 未发出的 002579 / 688766 不得被永久写入 fired
        assert ("2026-12-28", "688525", "NEXT_DAY_BREAK_EXIT") in dlg._watchlist_broadcast_fired
        assert ("2026-12-28", "002579", "EXHAUSTION_3V_BREAK") not in dlg._watchlist_broadcast_fired
        assert ("2026-12-28", "688766", "EXHAUSTION_PRESSURE_WARN") not in dlg._watchlist_broadcast_fired

        # 模拟退避到期后重发成功
        for k in list(dlg._watchlist_broadcast_retry_at.keys()):
            dlg._watchlist_broadcast_retry_at[k] = 0.0
        dlg._emit_watchlist_voice_alerts(res)
        assert len(call_batches) == 2
        assert {e["code"] for e in call_batches[1]} == {"002579", "688766"}
        assert ("2026-12-28", "002579", "EXHAUSTION_3V_BREAK") in dlg._watchlist_broadcast_fired
        assert ("2026-12-28", "688766", "EXHAUSTION_PRESSURE_WARN") in dlg._watchlist_broadcast_fired
    finally:
        dlg.close()
        dlg.deleteLater()
        parent.deleteLater()
    AlertAckManager.reset_for_test()


def test_watchlist_analytics_enriches_ipc_live_rows(monkeypatch):
    from ats.tdx_watchlist_monitor import WatchlistAnalytics

    analytics = WatchlistAnalytics()
    monkeypatch.setattr(
        analytics,
        "_context_from_catcher_cache",
        lambda code, day, prev: {
            "ma5": 10.2, "ma10": 10.0, "ma20": 9.8, "ret20d": 8.0, "days_since_high": 2,
            "last_high": 10.5, "last_low": 9.9,
            "prev2_amt": 0.0, "prev2_vol": 0.0, "prev4_amt": 0.0, "prev4_vol": 0.0,
            "prev9_amt": 0.0, "prev9_vol": 0.0,
            "vwap_3d_prev": 10.1, "vwap_5d_prev": 10.0, "vwap_10d_prev": 9.9,
            "ret5d": -4.0, "exhaustion_ok": True,
        },
    )
    monkeypatch.setattr("ats.tdx_watchlist_monitor._read_local_daily", lambda *a, **kw: None)
    now = datetime(2026, 12, 28, 10, 15, 0)
    ipc_rows = [
        {
            "code": "002579", "name": "中京电子", "source": "IPC", "freshness": "实时",
            "price": 10.4, "open": 10.0, "high": 10.45, "low": 9.98, "last_close": 10.0,
            "pct": 4.0, "amount": 1.03e8, "vol": 1.0e5, "_quote_ts": now.timestamp(),
        }
    ]
    analytics.update(ipc_rows, fetcher=None, mode="day_open", now=now, cancelled=lambda: False)
    assert ipc_rows[0]["tdx_structure"] == "主升浪"
    assert ipc_rows[0]["tdx_sprint_stage"].startswith("🔥")


def test_main_uptrend_engine_stages_npz_and_dialog(tmp_path, qapp):
    from ats.fusion.daily_position_matrix import DailyHistoryCube
    from ats.fusion.tide_main_uptrend import (
        MainUptrendMatrix,
        STAGE_BASE_BREAKOUT,
        STAGE_CHANNEL_UPTREND,
        STAGE_OVEREXTENDED,
        STAGE_SEALED,
        STAGE_TREND_PULLBACK,
        build_main_uptrend_matrix_from_cube,
        compute_main_uptrend_slot,
    )
    from ats.fusion.catcher_alignment import CatcherAlignmentEngine
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    # 构造 70 日合成日线：
    # 000001: 底部筑底横盘后放量突破 -> BASE_BREAKOUT
    # 000002: 稳步上行后轻度回踩 MA5/MA10 -> TREND_PULLBACK
    # 000003: 持续多头上升通道 -> CHANNEL_UPTREND
    # 000004: 短期暴涨过热 -> OVEREXTENDED
    # 000005: 空头下跌趋势 -> NONE
    n_days = 70
    dates = [f"2026-{(i // 22) + 9:02d}-{(i % 22) + 1:02d}" for i in range(n_days)]
    codes = ("000001", "000002", "000003", "000004", "000005")
    c = np.zeros((n_days, 5), dtype=np.float32)
    h = np.zeros((n_days, 5), dtype=np.float32)
    l = np.zeros((n_days, 5), dtype=np.float32)
    v = np.full((n_days, 5), 1000.0, dtype=np.float64)

    # 000001: 底部 10 元震荡，末 5 天抬升突破至 11.4 并放量
    c[:, 0] = 10.0
    c[30:40, 0] = 9.8
    c[40:65, 0] = 10.1 + np.linspace(0, 0.3, 25)
    c[65:, 0] = [10.6, 10.8, 11.0, 11.2, 11.4]
    v[67:, 0] = 2500.0

    # 000002: 前 45 天横盘 10，随后 22 天稳步拉升到 12.6，末 3 天轻度回踩到 12.3
    c[:45, 1] = 10.0
    c[45:67, 1] = np.linspace(10.0, 12.6, 22)
    c[67:, 1] = [12.5, 12.4, 12.3]

    # 000003: 前 45 天横盘 10，随后 22 天匀速拉升至 13.5，末 3 天加速上沿至 14.8 -> CHANNEL_UPTREND
    c[:45, 2] = 10.0
    c[45:67, 2] = np.linspace(10.0, 13.5, 22)
    c[67:, 2] = [14.0, 14.4, 14.8]

    # 000004: 底部 10 暴涨至 24
    c[:45, 3] = 10.0
    c[45:, 3] = np.linspace(10.0, 24.0, 25)

    # 000005: 20 -> 10 下跌空头
    c[:, 4] = np.linspace(20.0, 10.0, n_days)

    h[:] = c * 1.01
    l[:] = c * 0.99
    cube = DailyHistoryCube(dates=dates, codes=codes, open_m=c, high_m=h, low_m=l, close_m=c, vol_m=v, amount_m=c * v)
    target_day = "2026-12-28"
    mat = build_main_uptrend_matrix_from_cube(cube, target_day, names=("底转股", "回踩股", "通道股", "过热股", "空头股"))
    assert mat.is_full is True
    assert int(mat.daily_stage[0]) == STAGE_BASE_BREAKOUT
    assert int(mat.daily_stage[1]) == STAGE_TREND_PULLBACK
    assert int(mat.daily_stage[2]) == STAGE_CHANNEL_UPTREND
    assert int(mat.daily_stage[3]) == STAGE_OVEREXTENDED
    assert int(mat.daily_stage[4]) == 0

    # NPZ 原子落盘与 aligned_to
    npz_p = tmp_path / "main_uptrend_matrix_2026-12-28.npz"
    mat.save_npz(npz_p)
    loaded = MainUptrendMatrix.load_npz(npz_p)
    aligned = loaded.aligned_to(("000005", "000002", "000001"))
    assert int(aligned.daily_stage[1]) == STAGE_TREND_PULLBACK
    assert int(aligned.daily_stage[2]) == STAGE_BASE_BREAKOUT

    # 盘中严格因果计算 + 封板隐藏
    frame = {
        "day": target_day,
        "latest": 1,
        "minutes": np.array([570, 600], dtype=np.int32),
        "codes": list(codes),
        "names": ["底转股", "回踩股", "通道股", "过热股", "空头股"],
        "sectors": ["[行业]软件服务"],
        "stock_ids": np.array([0, 1, 2], dtype=np.int32),
        "sector_ids": np.array([0, 0, 0], dtype=np.int32),
        "sizes": np.array([50.0], dtype=np.float32),
        "prices": np.vstack([c[-1], [11.5, 12.4, 16.25, 24.5, 9.8]]).astype(np.float32),
        "day_pct_stock": np.array([[0, 0, 0, 0, 0], [0.9, 0.8, 9.9, 2.0, -2.0]], dtype=np.float32),
        "vwap_bias_stock": np.array([[0, 0, 0, 0, 0], [0.5, 0.3, 1.0, 0.5, -1.5]], dtype=np.float32),
        "stock_vol_ratio": np.array([[1, 1, 1, 1, 1], [1.8, 1.1, 2.2, 1.5, 0.8]], dtype=np.float32),
        "strength": np.zeros((2, 5), dtype=np.float32),
        "stock_anomaly": np.full((2, 5), 50.0, dtype=np.float32),
    }
    res_all = compute_main_uptrend_slot(frame, 1, loaded, only_actionable=False)
    sm_all = res_all["stage_map"]
    assert sm_all["000001"]["stage"] == STAGE_BASE_BREAKOUT
    assert sm_all["000002"]["stage"] == STAGE_TREND_PULLBACK
    assert sm_all["000003"]["stage"] == STAGE_SEALED
    assert sm_all["000004"]["stage"] == STAGE_OVEREXTENDED
    assert "000005" not in sm_all

    res_buy = compute_main_uptrend_slot(frame, 1, loaded, only_actionable=True)
    buy_codes = {r["code"] for r in res_buy["rows"]}
    assert buy_codes == {"000001", "000002"}

    # StockCatchDialog 主升结构 Tab 与互斥切换验证
    eng = CatcherAlignmentEngine.get_instance()
    old_mu, old_day = eng._main_uptrend_ctx, eng._main_uptrend_ctx_day
    eng._main_uptrend_ctx = loaded
    eng._main_uptrend_ctx_day = target_day
    parent = QWidget()
    dlg = StockCatchDialog(lambda *a: "", str(tmp_path / "wc.json"), parent)
    try:
        dlg.update_frame(frame, 1, "回放")
        dlg.main_uptrend_button.setChecked(True)
        qapp.processEvents()
        assert dlg.exhaustion_sprint_button.isChecked() is False
        assert dlg.v3_pendulum_button.isChecked() is False
        assert dlg.buyable_only_button.isVisibleTo(dlg) is False or dlg.buyable_only_button.isEnabled() is True
        assert dlg.model.rowCount() == 2
        assert "主升结构" in dlg.status.text()
        dlg.exhaustion_sprint_button.setChecked(True)
        qapp.processEvents()
        assert dlg.main_uptrend_button.isChecked() is False
    finally:
        eng._main_uptrend_ctx, eng._main_uptrend_ctx_day = old_mu, old_day
        dlg.close()
        dlg.deleteLater()
        parent.deleteLater()


def test_main_uptrend_real_h5_000158_and_600410():
    if not os.path.exists("G:/tdx_all_df_300.h5"):
        pytest.skip("本地 RAMDisk tdx_all_df_300.h5 不存在")
    from ats.fusion.daily_position_matrix import DailyHistoryCube
    from ats.fusion.tide_main_uptrend import (
        STAGE_BASE_BREAKOUT,
        STAGE_NONE,
        STAGE_TREND_PULLBACK,
        build_main_uptrend_matrix_from_cube,
    )

    cube = DailyHistoryCube.from_hdf5(None, max_days=90)
    m_1114 = build_main_uptrend_matrix_from_cube(cube, "2026-11-14")
    m_1119 = build_main_uptrend_matrix_from_cube(cube, "2026-11-19")
    m_1124 = build_main_uptrend_matrix_from_cube(cube, "2026-11-24")
    m_1127 = build_main_uptrend_matrix_from_cube(cube, "2026-11-27")
    m_1228 = build_main_uptrend_matrix_from_cube(cube, "2026-12-28")

    i158 = m_1119.codes.index("000158")
    i410 = m_1114.codes.index("600410")
    assert int(m_1119.daily_stage[i158]) == STAGE_BASE_BREAKOUT
    assert int(m_1127.daily_stage[i158]) == STAGE_TREND_PULLBACK
    assert int(m_1228.daily_stage[i158]) == STAGE_NONE
    assert int(m_1114.daily_stage[i410]) == STAGE_BASE_BREAKOUT
    assert int(m_1124.daily_stage[i410]) == STAGE_TREND_PULLBACK
    assert int(m_1228.daily_stage[i410]) == STAGE_NONE


def test_toast_no_click_defaults_to_continue_observe_and_re_alerts(qapp, monkeypatch):
    from ats.alert_notifier import AlertAckManager, AlertNotifier, InAppToastWidget
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster
    from ats.signal_convergence_hub import SignalConvergenceHub

    mgr = AlertAckManager.reset_for_test()
    notifier = AlertNotifier.get_instance()
    notifier._enable_convergence_gate_in_test = False
    hub = SignalConvergenceHub.get_instance()
    hub.reset_for_test() if hasattr(hub, "reset_for_test") else None

    # 1. 无点击关闭 Toast -> 默认进入继续观察（auto_default=True）
    t0 = time.time()
    toast = InAppToastWidget(
        "⭐ 黄金特异信号 [TDX自选监控]: 佰维存储 (688525)",
        "【逻辑】: 次日不及预期预警",
        code="688525",
        source="TDX自选监控",
        show_ack_actions=True,
        alert_kind="NEXT_DAY_WEAK_OPEN",
        price=128.0,
        day_pct=-1.0,
        stock_name="佰维存储",
    )
    toast.close()
    qapp.processEvents()
    st = mgr.get_status("688525")
    assert st["mode"] == "observing"

    # 2. 已手动静音时，无点击关闭不得降级覆盖为 observing
    mgr.ack_mute_today("688525", name="佰维存储", kind="NEXT_DAY_WEAK_OPEN", source="TDX自选监控", now_ts=t0)
    toast_m = InAppToastWidget(
        "⭐ 黄金特异信号 [TDX自选监控]: 佰维存储 (688525)",
        "【逻辑】: 次日不及预期预警",
        code="688525",
        source="TDX自选监控",
        show_ack_actions=True,
        alert_kind="NEXT_DAY_WEAK_OPEN",
        price=128.0,
        day_pct=-1.0,
        stock_name="佰维存储",
    )
    toast_m.close()
    qapp.processEvents()
    assert mgr.get_status("688525")["mode"] == "muted"

    # 3. 急跌 >= 1.5% / 观察期满穿透 CatcherBroadcaster + SignalConvergenceHub 放行重报
    mgr.unmute_today("688525", name="佰维存储", now_ts=t0)
    dispatched = []
    bc = CatcherBroadcaster(
        notifier_provider=lambda: SimpleNamespace(
            _notify_queue=(),
            notify_special_signal=lambda **kw: (dispatched.append(kw) or True),
        ),
        bypass_session_check=True,
        enable_convergence_hub=True,
    )
    monkeypatch.setattr("ats.fusion.tide_exhaustion_sprint.is_watchlist_exit_voice_enabled", lambda: True)

    ev1 = [{
        "kind": "NEXT_DAY_WEAK_OPEN",
        "source": "TDX自选监控",
        "code": "688525",
        "name": "佰维存储",
        "price": 128.0,
        "day_pct": -1.0,
        "day_open": 129.0,
        "prev_close": 129.3,
        "is_holding": True,
        "is_watched": True,
    }]
    sent1 = bc.process_updates([], [], exhaustion_sprint_events=ev1, now=t0)
    assert len(sent1) == 1
    mgr.set_continue_observe("688525", name="佰维存储", kind="NEXT_DAY_WEAK_OPEN", source="TDX自选监控", price=128.0, day_pct=-1.0, snooze_sec=600.0, is_risk=True, auto_default=True, now_ts=t0 + 1)

    # 30 秒后无恶化 -> 拦截
    sent_snooze = bc.process_updates([], [], exhaustion_sprint_events=ev1, now=t0 + 30)
    assert sent_snooze == []

    # 60 秒后跌幅扩大 >= 1.5% -> 立即穿透 900s 冷却与 ConvergenceHub 再次放行
    ev2 = [dict(ev1[0], price=125.8, day_pct=-2.7)]
    sent_esc = bc.process_updates([], [], exhaustion_sprint_events=ev2, now=t0 + 60)
    assert len(sent_esc) == 1
    assert "异动升级" in dispatched[-1]["reason"]

    # 再次默认观察，期满 600s 后复查放行
    mgr.set_continue_observe("688525", name="佰维存储", kind="NEXT_DAY_WEAK_OPEN", source="TDX自选监控", price=125.8, day_pct=-2.7, snooze_sec=600.0, is_risk=True, auto_default=True, now_ts=t0 + 61)
    sent_exp = bc.process_updates([], [], exhaustion_sprint_events=ev2, now=t0 + 670)
    assert len(sent_exp) == 1
    assert "复查提醒" in dispatched[-1]["reason"]
    AlertAckManager.reset_for_test()


def test_cross_day_rollover_clears_all_mute_fired_and_cooldown_state(qapp, monkeypatch):
    from ats.alert_notifier import AlertAckManager, AlertNotifier
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster
    from ats.signal_convergence_hub import SignalCandidate, SignalConvergenceHub
    from ats.ui import tdx_watchlist_dialog as dlg_mod

    mgr = AlertAckManager.reset_for_test()
    t_d1 = datetime(2026, 12, 28, 14, 0, 0).timestamp()
    t_d2 = datetime(2026, 12, 29, 9, 35, 0).timestamp()

    mgr.ack_mute_today("688525", name="佰维存储", kind="NEXT_DAY_BREAK_EXIT", source="TDX自选监控", now_ts=t_d1)
    assert mgr.should_suppress("688525", kind="NEXT_DAY_BREAK_EXIT", now_ts=t_d1 + 10)[0] is True

    # AlertNotifier 跨日自动清零观察层、冷却与 AlertAckManager
    notifier = AlertNotifier.get_instance()
    notifier._reset_daily_state_if_needed(t_d1)
    notifier._observer_alert_state["688525|EBB_RISK"] = {"ts": t_d1, "score": 96.0, "prio_rank": 1}
    notifier._stock_alert_state["688525"] = {"ts": t_d1, "score": 96.0, "reason": "x"}
    notifier._reset_daily_state_if_needed(t_d2)
    assert notifier._observer_alert_state == {}
    assert notifier._stock_alert_state == {}
    assert mgr.get_status("688525", now_ts=t_d2)["mode"] == ""

    # CatcherBroadcaster & SignalConvergenceHub 跨日自动清零冷却与池状态
    bc = CatcherBroadcaster(bypass_session_check=True, enable_convergence_hub=False)
    bc._reset_if_new_day("2026-12-28")
    bc._last_exhaustion_cd[("688525", "NEXT_DAY_BREAK_EXIT")] = t_d1
    bc._reset_if_new_day("2026-12-29")
    assert bc._last_exhaustion_cd == {}

    hub = SignalConvergenceHub()
    hub._reset_if_new_day("2026-12-28")
    hub.evaluate_and_admit(
        SignalCandidate(code="688525", name="佰维存储", source="TDX自选监控", direction="RISK", signal_kind="NEXT_DAY_BREAK_EXIT", reason="次日破位止损", raw_score=96.0, is_holding=True, ts=t_d1)
    )
    assert len(hub._pool) == 1
    hub._reset_if_new_day("2026-12-29")
    assert len(hub._pool) == 0

    # TdxWatchlistDialog 跨日清零 + 行级 trade_date 门禁阻断昨日旧行污染
    monkeypatch.setattr(dlg_mod, "load_config_snapshot", lambda *a, **kw: {"tdx_watchlist_exit_voice_enabled": True})
    monkeypatch.setattr(dlg_mod, "save_config_nodes_async", lambda *a, **kw: True)
    parent = QWidget()
    dlg = dlg_mod.TdxWatchlistDialog(parent)
    try:
        dlg._day = date(2026, 12, 28)
        dlg._watchlist_broadcast_day = "2026-12-28"
        dlg._watchlist_broadcast_fired.add(("2026-12-28", "688525", "NEXT_DAY_BREAK_EXIT"))
        dlg._watchlist_broadcast_retry_at[("2026-12-28", "002579", "EXHAUSTION_3V_BREAK")] = t_d1 + 20.0
        mgr.ack_mute_today("002579", name="中京电子", now_ts=t_d1)

        # 模拟跨日：_check_day 清空所有昨日 fired / retry_at / ack
        calls = []
        dlg._watchlist_broadcaster = SimpleNamespace(
            process_updates=lambda *a, **kw: calls.append(list(kw.get("exhaustion_sprint_events", ()))) or [
                {"code": e["code"], "kind": e["kind"]} for e in kw.get("exhaustion_sprint_events", ())
            ]
        )
        monkeypatch.setattr(dlg, "_request_tdx_ipc_baseline", lambda: None)
        res_d2 = SimpleNamespace(
            nonstocks=False,
            active=True,
            day=date(2026, 12, 29),
            rows=[
                {
                    "code": "000001", "name": "昨日残余", "freshness": "实时", "trade_date": "2026-12-28",
                    "price": 10.0, "pct": -3.0, "open": 10.3, "last_close": 10.3,
                    "tdx_vwap": 10.1, "tdx_vwap3": 10.2, "tdx_vwap5": 10.3,
                    "tdx_sprint_stage": "🚨破昨低·止损", "watchlist": "099.blk",
                },
                {
                    "code": "688525", "name": "佰维存储", "freshness": "实时", "trade_date": "2026-12-29",
                    "price": 124.0, "pct": -2.5, "open": 126.0, "last_close": 127.2,
                    "tdx_vwap": 125.0, "tdx_vwap3": 128.0, "tdx_vwap5": 131.0,
                    "tdx_sprint_stage": "🚨破昨低·止损", "watchlist": "099.blk",
                },
            ],
        )
        dlg._emit_watchlist_voice_alerts(res_d2)
        assert len(calls) == 1
        assert [e["code"] for e in calls[0]] == ["688525"]
        assert ("2026-12-28", "688525", "NEXT_DAY_BREAK_EXIT") not in dlg._watchlist_broadcast_fired
        assert ("2026-12-29", "688525", "NEXT_DAY_BREAK_EXIT") in dlg._watchlist_broadcast_fired
    finally:
        dlg.close()
        dlg.deleteLater()
        parent.deleteLater()
    AlertAckManager.reset_for_test()


def test_watchlist_locate_stock_filtered_out_links_and_opens_detail(qapp, monkeypatch):
    from ats.ui import tdx_watchlist_dialog as dlg_mod

    monkeypatch.setattr(dlg_mod, "load_config_snapshot", lambda *a, **kw: {"tdx_watchlist_filter_enabled": True})
    monkeypatch.setattr(dlg_mod, "save_config_nodes_async", lambda *a, **kw: True)

    linked = []
    opened = []

    class FakeMain(QWidget):
        def get_stock_name(self, code):
            return {"002368": "太极股份"}.get(str(code).zfill(6), code)

        def link_stock(self, code, name, date=None, force=False):
            linked.append((code, name, force))

        def on_stock_clicked(self, code, name, context_info=None, batch_codes=None):
            opened.append((code, name, context_info))

    main = FakeMain()
    dlg = dlg_mod.TdxWatchlistDialog(main)
    try:
        assert dlg.filter_enabled.isChecked() is True
        visible_row = {"code": "000001", "name": "平安银行", "pct": 1.2, "price": 11.0}
        hidden_row = {
            "code": "002368",
            "name": "太极股份",
            "pct": -7.2,
            "price": 16.11,
            "watchlist": "099.blk",
            "tdx_sprint_stage": "🚨破昨低·止损",
        }
        dlg._model.replace_rows([visible_row], dlg._get_columns(), {})
        dlg._last_result = SimpleNamespace(rows=[visible_row, hidden_row])
        dlg._pending_linkage = ("000001", "平安银行")
        dlg.linkage_timer.start()

        ok = dlg.locate_stock_in_table(
            "002368",
            auto_popup=True,
            reason="【打分】: 96.0分 | 【胜率】: 次日破位止损\n【逻辑】: 次日不及预期破位止损，太极股份(002368)",
        )
        assert ok is True
        assert dlg.filter_enabled.isChecked() is True
        assert dlg._pending_linkage is None
        assert not dlg.linkage_timer.isActive()
        assert linked == [("002368", "太极股份", True)]
        assert len(opened) == 1
        assert opened[0][0] == "002368"
        assert opened[0][1] == "太极股份"
        ctx = opened[0][2]
        assert "TDX自选监控" in ctx["position"]
        assert "隐藏" in ctx["position"]
        assert "次日不及预期破位止损" in ctx["reason"]
        assert "099.blk" in ctx["status"]
    finally:
        dlg.close()
        dlg.deleteLater()
        main.deleteLater()


def test_watchlist_locate_stock_visible_row_selects_and_links(qapp, monkeypatch):
    from ats.ui import tdx_watchlist_dialog as dlg_mod

    monkeypatch.setattr(dlg_mod, "load_config_snapshot", lambda *a, **kw: {"tdx_watchlist_filter_enabled": True})
    monkeypatch.setattr(dlg_mod, "save_config_nodes_async", lambda *a, **kw: True)

    linked = []
    opened = []

    class FakeMain(QWidget):
        _detail_dialog = None

        def link_stock(self, code, name, date=None, force=False):
            linked.append((code, name, force))

        def on_stock_clicked(self, code, name, context_info=None, batch_codes=None):
            opened.append((code, name, context_info))

    main = FakeMain()
    dlg = dlg_mod.TdxWatchlistDialog(main)
    try:
        rows = [
            {"code": "000001", "name": "平安银行", "pct": 1.2, "price": 11.0},
            {"code": "002368", "name": "太极股份", "pct": -7.2, "price": 16.11},
        ]
        dlg._model.replace_rows(rows, dlg._get_columns(), {})

        ok = dlg.locate_stock_in_table("002368", auto_popup=True, reason="次日不及预期破位止损")
        assert ok is True
        cur_idx = dlg.table.currentIndex()
        assert cur_idx.isValid()
        assert dlg._model.rows[cur_idx.row()]["code"] == "002368"
        assert linked == [("002368", "太极股份", True)]
        assert opened == []
    finally:
        dlg.close()
        dlg.deleteLater()
        main.deleteLater()


def test_activate_and_locate_tdx_watchlist_uses_correct_opener_and_fallback(qapp, monkeypatch):
    import ats.alert_notifier as an_mod

    calls = []

    class TdxWatchlistDialog(QWidget):
        def __init__(self, mw):
            super().__init__()
            self.main_window = mw

        def locate_stock_in_table(self, code, auto_popup=False, reason=""):
            calls.append(("wl_locate", code, auto_popup))
            return False

    class ATSMainWindow(QWidget):
        def __init__(self):
            super().__init__()
            self._tdx_watchlist_dialog = None

        def open_tdx_watchlist_monitor(self):
            calls.append(("open_tdx_watchlist_monitor",))
            self._tdx_watchlist_dialog = TdxWatchlistDialog(self)
            return self._tdx_watchlist_dialog

        def get_stock_name(self, code):
            return "太极股份" if code == "002368" else code

        def link_stock(self, code, name, force=False):
            calls.append(("mw_link", code, name, force))

        def on_stock_clicked(self, code, name, context_info=None):
            calls.append(("mw_detail", code, name, context_info))

        def show(self):
            raise AssertionError("不得拉起 ATSMainWindow 本身")

        def raise_(self):
            raise AssertionError("不得置前 ATSMainWindow 本身")

    mw = ATSMainWindow()
    try:
        monkeypatch.setattr(qapp, "topLevelWidgets", lambda: [mw])
        monkeypatch.setattr(an_mod, "_bring_window_only_to_front", lambda w: calls.append(("front", w.__class__.__name__)))

        an_mod.activate_and_locate_target_window(
            None,
            "002368",
            reason="【打分】: 96.0分\n【逻辑】: 次日不及预期破位止损",
            source="TDX自选监控",
        )
        assert ("open_tdx_watchlist_monitor",) in calls
        assert ("front", "TdxWatchlistDialog") in calls
        assert ("wl_locate", "002368", True) in calls
        assert ("mw_link", "002368", "太极股份", True) in calls
        detail_calls = [c for c in calls if c[0] == "mw_detail"]
        assert len(detail_calls) == 1
        assert detail_calls[0][1:3] == ("002368", "太极股份")
        assert "次日不及预期破位止损" in detail_calls[0][3]["reason"]
    finally:
        if mw._tdx_watchlist_dialog is not None:
            mw._tdx_watchlist_dialog.deleteLater()
        mw.deleteLater()


def test_stock_detail_preserves_explicit_context_info_on_reuse(qapp, monkeypatch):
    from ats.ui.main_window import ATSMainWindow, StockDetailDialog

    class FakeMw(QWidget):
        current_df = None
        df_realtime = None

        def get_stock_name(self, code):
            return "太极股份" if code == "002368" else "峨眉山A"

        def link_stock(self, code, name, force=False):
            pass

    FakeMw._ensure_context_info = ATSMainWindow._ensure_context_info
    mw = FakeMw()
    # 验证 _ensure_context_info 不覆盖显式传入的 position 与 reason
    explicit_ctx = {
        "position": "TDX自选监控 (当前筛选隐藏)",
        "reason": "次日不及预期破位止损",
        "status": "",
    }
    merged = mw._ensure_context_info("002368", "太极股份", explicit_ctx)
    assert merged["position"] == "TDX自选监控 (当前筛选隐藏)"
    assert merged["reason"] == "次日不及预期破位止损"
    assert "002368" in merged["status"]

    # 验证 StockDetailDialog.switch_to_code 复用时刷新显式上下文
    monkeypatch.setattr(StockDetailDialog, "_scan_kernel_trace", lambda self: setattr(self, "kernel_info", {}))
    dlg = StockDetailDialog(
        "000888",
        "峨眉山A",
        None,
        {"position": "默认来源", "reason": "默认理由", "status": "默认状态"},
        parent=mw,
    )
    try:
        dlg.switch_to_code("002368", "太极股份", context_info=explicit_ctx)
        assert dlg.lbl_pos_val.text() == "TDX自选监控 (当前筛选隐藏)"
        assert dlg.lbl_reason_val.text() == "次日不及预期破位止损"
    finally:
        dlg._trace_closed = True
        dlg.close()
        dlg.deleteLater()
        mw.deleteLater()


