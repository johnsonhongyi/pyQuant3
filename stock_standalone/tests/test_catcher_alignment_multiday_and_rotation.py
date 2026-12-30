# -*- coding: utf-8 -*-
"""全链路专项测试：四维对齐、板块跟随去弱留强、多日跟踪盈利统计、持续语音轮转播报及 Qt 看板联动。"""
import os
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication

from ats.fusion.catcher_alignment import (
    CatcherAlignmentEngine,
    CatcherMultiDayLedger,
    SectorRotationTracker,
    classify_profit_state,
    classify_signal_gradient,
)
from ats.fusion.catcher_broadcaster import CatcherBroadcaster
from ats.fusion.tide_discovery import stock_catch_timeline

_QAPP = None


def _get_app():
    global _QAPP
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QAPP = app
    return app


def test_signal_gradient_and_profit_state():
    g4, lbl4, keep4, _ = classify_signal_gradient(
        sector_follow_strength=72.0,
        resonance_count=3,
        strong_days=2,
        cum_return_pct=11.5,
        open_low=True,
    )
    assert g4 == 4 and "G4" in lbl4 and keep4 is True

    g3, lbl3, keep3, _ = classify_signal_gradient(
        sector_follow_strength=55.0,
        resonance_count=2,
        stock_tier=2,
    )
    assert g3 == 3 and "G3" in lbl3 and keep3 is True

    g2, lbl2, keep2, _ = classify_signal_gradient(
        sector_follow_strength=54.0,
        resonance_count=1,
        stock_tier=2,
    )
    assert g2 == 2 and "G2" in lbl2 and keep2 is True

    g0, lbl0, keep0, _ = classify_signal_gradient(
        sector_follow_strength=22.0,
        resonance_count=1,
        vwap_bias=-0.6,
        broken=True,
    )
    assert g0 == 0 and "G0" in lbl0 and keep0 is False

    assert classify_profit_state(12.4, 2.0) == "🔥主升盈利"
    assert classify_profit_state(4.5, 1.5) == "📈稳健浮盈"
    assert classify_profit_state(3.0, 6.2) == "⚠️回撤观察"
    assert classify_profit_state(-6.0, 7.0) == "🛑破位止损"


def test_multiday_ledger_persistence_and_stats(tmp_path):
    path = tmp_path / "catcher_ledger.json"
    ledger = CatcherMultiDayLedger(ledger_path=str(path), persist_enabled=True, save_interval_s=0.1)

    # Day 1：光迅科技首次在潮汐+热榜共振挖掘，基准价 40.00
    it1, tr1 = ledger.upsert_observation(
        code="002281",
        name="光迅科技",
        day="2026-12-01",
        ts=1796090000.0,
        price=40.0,
        day_pct=4.5,
        sector="CPO概念",
        sector_follow_strength=78.0,
        sources=["tide", "hot_pool"],
        gradient=3,
        gradient_label="G3 共振确认",
        strong_keep=True,
    )
    assert it1 is not None and tr1["is_first_catch_today"] is True
    assert it1.first_catch_price == 40.0

    # Day 2：继续走强至 44.00 (+10%)
    it2, tr2 = ledger.upsert_observation(
        code="002281",
        name="光迅科技",
        day="2026-12-02",
        ts=1796176400.0,
        price=44.0,
        day_pct=10.0,
        sector="CPO概念",
        sector_follow_strength=84.0,
        sources=["tide", "dragon", "ladder"],
        gradient=4,
        gradient_label="G4 主升领涨",
        strong_keep=True,
    )
    assert tr2["is_new_multiday_carry_today"] is True
    assert it2.first_catch_price == 40.0  # 首次挖掘基准价绝不被改写
    assert it2.days_tracked == 2
    assert it2.strong_days == 2
    assert it2.cum_return_pct == pytest.approx(10.0, abs=0.05)
    assert it2.profit_state == "🔥主升盈利"

    # Day 3：仅通过实时价格刷新（即使未新上榜，仍跟踪至 48.00 -> +20%）
    carry_trans = ledger.update_prices_only(
        "2026-12-03",
        1796262800.0,
        {"002281": {"price": 48.0, "pct": 9.09, "vwap_bias": 1.2, "sector_follow_strength": 82.0}},
    )
    assert len(carry_trans) == 1
    assert ledger.get("002281").cum_return_pct == pytest.approx(20.0, abs=0.05)
    assert ledger.get("002281").days_tracked == 3

    # 再加一只走弱淘汰股
    ledger.upsert_observation(
        code="000002",
        name="弱势股",
        day="2026-12-03",
        ts=1796262800.0,
        price=9.4,
        day_pct=-6.0,
        sector="地产",
        sector_follow_strength=20.0,
        sources=["tide"],
        gradient=0,
        gradient_label="G0 走弱淘汰",
        strong_keep=False,
        evict_reason="破位",
        broken=True,
    )
    assert ledger.flush() is True

    # 重建实例恢复持久化状态与统计
    reloaded = CatcherMultiDayLedger(ledger_path=str(path), persist_enabled=True)
    assert reloaded.get("002281").first_catch_price == 40.0
    assert reloaded.get("002281").cum_return_pct == pytest.approx(20.0, abs=0.05)
    stats = reloaded.compute_stats("2026-12-03")
    assert stats["total"] == 2
    assert stats["active_strong"] == 1
    assert stats["multiday_count"] == 1
    assert stats["win_rate"] == 50.0
    assert stats["strong_wave_count"] == 1
    assert stats["top_leader"]["code"] == "002281"


def test_sector_rotation_tracker_debounce_and_events():
    tracker = SectorRotationTracker(confirm_ticks=2, cooldown_sec=600.0)
    day = "2026-12-04"
    t0 = 1796349000.0

    def mk(sec, fs, tier=2, peers=6, dp=2.0, lead_c="002281", lead_n="光迅科技"):
        return {
            "sector": sec, "follow_strength": fs, "score": fs, "tier": tier,
            "peers": peers, "day_pct": dp, "vwap_bias": 0.5,
            "lead_code": lead_c, "lead_name": lead_n, "lead_pct": 6.5, "lead_px": 45.0,
        }

    # 初始帧建立基准：半导体 + 算力
    assert tracker.step(day, t0, [mk("半导体", 75), mk("算力", 68), mk("医药", 50)]) == []

    # 单帧抖动：CPO 只出现 1 帧，不得误报轮转
    ev1 = tracker.step(day, t0 + 30, [mk("CPO", 78), mk("半导体", 40, tier=4), mk("医药", 50)])
    assert ev1 == []

    # 连续第 2 帧确认：CPO 登顶，原主线半导体降温，触发板块轮转！
    ev2 = tracker.step(day, t0 + 60, [mk("CPO", 80), mk("医药", 55), mk("半导体", 38, tier=4)])
    kinds = [e["kind"] for e in ev2]
    assert "SECTOR_ROTATION" in kinds
    rot = next(e for e in ev2 if e["kind"] == "SECTOR_ROTATION")
    assert rot["new_sector"] == "CPO"
    assert rot["old_sector"] == "半导体"
    assert "板块轮转提示" in rot["message"]
    assert "光迅科技" in rot["message"]


def test_broadcaster_all_five_channels_and_chinese_output(tmp_path):
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "b.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    captured = []

    class _FakeNotifier:
        _notify_queue = ()

        def notify_special_signal(self, **kwargs):
            captured.append(kwargs)
            return True

    bc = CatcherBroadcaster(notifier_provider=lambda: _FakeNotifier(), bypass_session_check=True)
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))

    # 插入一只昨日已抓、今日走强到 +7.5% 的多日跟踪标的
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-01", ts=now - 86400,
        price=40.0, day_pct=4.0, sector="CPO", sector_follow_strength=75.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    _, trans_carry = ledger.upsert_observation(
        code="002281", name="光迅科技", day=day, ts=now,
        price=44.0, day_pct=7.5, sector="CPO", sector_follow_strength=82.0,
        sources=["tide", "dragon"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    # 再插入一只当日首次挖掘股
    _, trans_first = ledger.upsert_observation(
        code="300502", name="新易盛", day=day, ts=now,
        price=190.0, day_pct=5.2, sector="CPO", sector_follow_strength=82.0,
        sources=["tide"], gradient=2, gradient_label="G2 板块跟强", strong_keep=True,
    )

    rot_evt = [{
        "kind": "SECTOR_ROTATION", "day": day, "ts": now,
        "new_sector": "CPO", "old_sector": "半导体", "follow_strength": 82.0,
        "lead_code": "002281", "lead_name": "光迅科技",
        "message": "板块轮转提示，CPO强势接力登顶，领涨龙头光迅科技涨幅+7.5%",
    }]

    sent = bc.process_updates(rot_evt, [trans_carry, trans_first], eng, now=now)
    kinds = {s["kind"] for s in sent}
    assert {"SECTOR_ROTATION", "MULTIDAY_CONTINUE", "FIRST_CATCH"}.issubset(kinds)
    for item in captured:
        assert "_" not in item["reason"]  # 严禁英文下划线泄露至语音
        assert item["alert_only"] is True

    # 冷却期满后触发环形强度热榜轮播
    rot_item = bc.tick_hot_rank_broadcast(
        eng, now=now + 1000.0, global_interval_sec=60.0, stock_cooldown_sec=900.0
    )
    assert rot_item is not None
    assert rot_item["kind"] == "HOT_RANK_ROTATION"


def test_stock_catch_timeline_sector_follow_filtering():
    # 构造 2 只同结构分个股：0 属于强势扩散板块(分78, tier=2), 1 属于走弱板块(分12, tier=5)
    frame = {
        "codes": ("002281", "000999"),
        "names": ("光迅科技", "弱势测试"),
        "latest": 0,
        "minutes": np.array([30], dtype=np.int16),
        "stock_score": np.array([[60.0, 60.0]], dtype=np.float32),
        "stock_structure": np.array([[60.0, 60.0]], dtype=np.float32),
        "stock_timing": np.array([[60.0, 60.0]], dtype=np.float32),
        "prices": np.array([[42.0, 10.0]], dtype=np.float32),
        "cum_strength": np.array([[2.0, 2.0]], dtype=np.float32),
        "day_pct_stock": np.array([[4.0, 4.0]], dtype=np.float32),
        "vwap_bias_stock": np.array([[1.0, 1.0]], dtype=np.float32),
        "stock_tier": np.array([[2, 2]], dtype=np.uint8),
        "stock_first": np.array([[0, 0]], dtype=np.int16),
        "sector_score": np.array([[78.0, 12.0]], dtype=np.float32),
        "sector_tier": np.array([[2, 5]], dtype=np.uint8),
        "sector_follow": np.array([[True, False]], dtype=bool),
        "stock_ids": np.array([0, 1], dtype=np.int32),
        "sector_ids": np.array([0, 1], dtype=np.int32),
    }
    rankings, first, entered = stock_catch_timeline(frame, limit=2)
    assert list(rankings[0]) == [0, 1]  # 强势主线股 002281 稳居第一


def test_qt_stock_catch_multiday_and_toast_locate(tmp_path):
    _get_app()
    from ats.ui.market_tide_stock_catch import StockCatchDialog, StockCatchModel
    from ats.alert_notifier import activate_and_locate_target_window

    assert len(StockCatchModel.HEADERS) == 19
    assert "信号梯度" in StockCatchModel.HEADERS
    assert "盈利状态" in StockCatchModel.HEADERS

    eng = CatcherAlignmentEngine.get_instance()
    eng.ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-04", ts=time.time(),
        price=40.0, day_pct=6.5, sector="CPO概念", sector_follow_strength=80.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )

    cfg = str(tmp_path / "catch.json")
    dlg = StockCatchDialog(lambda _d, _t, _i: "承接确认", cfg, None)
    try:
        dlg.multiday_button.setChecked(True)
        assert dlg.model.rowCount() >= 1
        assert "跟踪" in dlg.stats_bar.text()
        assert dlg.model.data(dlg.model.index(0, 0)) == "002281"
    finally:
        dlg.close()

    # 验证板块轮转消息路由协议不会抛错且能识别
    called = []

    class _FakeTideDlg:
        __name__ = "MarketTideDialog"

        def isVisible(self):
            return True

        def locate_stock_in_table(self, code, auto_popup=False, reason=""):
            called.append((code, auto_popup, reason))

    # 修改类名匹配 _cls_name
    _FakeTideDlg.__name__ = "MarketTideDialog"
    fake = _FakeTideDlg()
    activate_and_locate_target_window(fake, code="002281", reason="【板块轮转】新主线:CPO", source="潮汐板块轮转")
    assert len(called) == 1
    assert called[0][0] == "002281"


def test_backfill_multiday_ledger_with_mock_source_and_hot_pool(tmp_path):
    import json
    from ats.fusion.catcher_backfill import backfill_multiday_ledger

    hp_dir = tmp_path / "hp"
    hp_dir.mkdir()
    # Day 2 写入热榜核心领涨记录，验证历史双维共振可还原
    (hp_dir / "hot_pool_2026-12-02.json").write_text(
        json.dumps({
            "seats": {
                "002281": {
                    "seat": "CORE_LEADER",
                    "watch_score": 88.0,
                    "price": 44.0,
                    "pct": 8.0,
                    "primary_sector": "concept:CPO",
                    "last_valid_ts": 1796191199.0,
                    "evidence": {"structure_strength": {"open_low_vwap_confirmed": True}},
                }
            }
        }),
        encoding="utf-8",
    )

    def _mk_frame(day, start_ts, px_lead, pct_lead):
        return {
            "day": day,
            "start": start_ts,
            "latest": 0,
            "minutes": np.array([60], dtype=np.int16),
            "codes": ("002281", "000999"),
            "names": ("光迅科技", "杂毛股"),
            "sectors": ("CPO", "弱势板块"),
            "groups": (np.array([0], dtype=np.int32), np.array([1], dtype=np.int32)),
            "stock_ids": np.array([0, 1], dtype=np.int32),
            "sector_ids": np.array([0, 1], dtype=np.int32),
            "prices": np.array([[px_lead, 10.0]], dtype=np.float32),
            "day_pct_stock": np.array([[pct_lead, -1.0]], dtype=np.float32),
            "vwap_bias_stock": np.array([[1.2, -0.8]], dtype=np.float32),
            "cum_strength": np.array([[2.5, -1.2]], dtype=np.float32),
            "stock_score": np.array([[85.0, 20.0]], dtype=np.float32),
            "stock_structure": np.array([[82.0, 20.0]], dtype=np.float32),
            "stock_timing": np.array([[80.0, 20.0]], dtype=np.float32),
            "stock_tier": np.array([[2, 5]], dtype=np.uint8),
            "stock_phase": np.array([[2, 4]], dtype=np.uint8),
            "stock_first": np.array([[0, -1]], dtype=np.int16),
            "open_low_stock": np.array([[1, 0]], dtype=np.uint8),
            "sector_score": np.array([[82.0, 15.0]], dtype=np.float32),
            "sector_tier": np.array([[2, 5]], dtype=np.uint8),
            "sector_peers": np.array([[8, 1]], dtype=np.int16),
            "sector_follow": np.array([[True, False]], dtype=bool),
            "day_pct": np.array([[3.5, -1.2]], dtype=np.float32),
            "vwap_bias": np.array([[1.0, -0.5]], dtype=np.float32),
            "sector_lead": np.array([[0, 1]], dtype=np.int32),
        }

    frames = {
        "2026-12-01": _mk_frame("2026-12-01", 1796083200.0, 40.0, 4.0),
        "2026-12-02": _mk_frame("2026-12-02", 1796169600.0, 44.0, 10.0),
        "2026-12-03": _mk_frame("2026-12-03", 1796256000.0, 46.0, 4.5),
    }

    class _FakeSource:
        def refresh(self, req=""):
            if not req:
                return tuple(sorted(frames.keys())), None
            return tuple(sorted(frames.keys())), frames.get(req)

    ledger_path = tmp_path / "bf_ledger.json"
    ledger = CatcherMultiDayLedger(ledger_path=str(ledger_path), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    res = backfill_multiday_ledger(
        engine=eng,
        days=3,
        source=_FakeSource(),
        hot_pool_log_dir=str(hp_dir),
        include_hot_pool=True,
    )
    assert res["status"] == "ok"
    assert res["days"] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    it = eng.ledger.get("002281")
    assert it is not None
    assert it.first_catch_price == 40.0
    assert it.days_tracked == 3
    assert it.cum_return_pct == pytest.approx(15.0, abs=0.1)
    assert it.gradient == 4
    assert "hot_pool" in it.daily_history["2026-12-02"]["sources"]

    # 重建账本验证磁盘持久化一致
    reloaded = CatcherMultiDayLedger(ledger_path=str(ledger_path), persist_enabled=True)
    assert reloaded.get("002281").cum_return_pct == pytest.approx(15.0, abs=0.1)


def test_broadcaster_weak_evict_warn_only_for_high_gradient(tmp_path):
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "evict.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    captured = []

    class _FakeNotifier:
        _notify_queue = ()

        def notify_special_signal(self, **kwargs):
            captured.append(kwargs)
            return True

    bc = CatcherBroadcaster(notifier_provider=lambda: _FakeNotifier(), bypass_session_check=True)
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))

    # G3 高梯度标的破位跌出留强池 -> 必须触发 WEAK_EVICT_WARN
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-02", ts=now - 86400,
        price=40.0, day_pct=6.0, sector="CPO", sector_follow_strength=78.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    _, trans_g3_evict = ledger.upsert_observation(
        code="002281", name="光迅科技", day=day, ts=now,
        price=42.0, day_pct=-4.5, sector="CPO", sector_follow_strength=30.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False,
        evict_reason="破位跌破支撑", broken=True,
    )
    # G2 低梯度标的跌出留强池 -> 不得触发去弱预警噪音
    ledger.upsert_observation(
        code="000888", name="普通测试", day="2026-12-02", ts=now - 86400,
        price=10.0, day_pct=2.0, sector="其他", sector_follow_strength=54.0,
        sources=["tide"], gradient=2, gradient_label="G2 板块跟强", strong_keep=True,
    )
    _, trans_g2_evict = ledger.upsert_observation(
        code="000888", name="普通测试", day=day, ts=now,
        price=9.4, day_pct=-6.0, sector="其他", sector_follow_strength=25.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False,
        evict_reason="破位", broken=True,
    )

    sent = bc.process_updates([], [trans_g3_evict, trans_g2_evict], eng, now=now)
    assert len(sent) == 1
    assert sent[0]["kind"] == "WEAK_EVICT_WARN"
    assert sent[0]["code"] == "002281"
    assert "去弱淘汰预警" in captured[0]["reason"]
    assert "_" not in captured[0]["reason"]


def test_qt_catcher_track_detail_dialog_and_global_favorite_sync(tmp_path):
    _get_app()
    from ats.ui.catcher_stock_detail_dialog import CatcherTrackDetailDialog
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "ui.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-02", ts=1796169600.0,
        price=40.0, day_pct=5.0, sector="CPO", sector_follow_strength=75.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-03", ts=1796256000.0,
        price=45.0, day_pct=12.5, sector="CPO", sector_follow_strength=84.0,
        sources=["tide", "hot_pool", "dragon"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )

    class _FakeFavMgr:
        def __init__(self):
            self.favs = set()

        def is_favorite_stock(self, code):
            return str(code).zfill(6) in self.favs

        def toggle_favorite_stock(self, code):
            c = str(code).zfill(6)
            if c in self.favs:
                self.favs.remove(c)
            else:
                self.favs.add(c)

        def add_favorites_batch(self, codes):
            self.favs.update(str(c).zfill(6) for c in codes)

        def get_favorite_stocks(self):
            return set(self.favs)

    fav_mgr = _FakeFavMgr()
    linked = []
    detail_dlg = CatcherTrackDetailDialog(
        "002281",
        engine=eng,
        on_link_stock=lambda c, n: linked.append((c, n)),
        favorite_manager=fav_mgr,
    )
    try:
        detail_dlg.resize(780, 560)
        detail_dlg.curve.repaint()
        assert detail_dlg.table.rowCount() == 2
        assert "40.00" in detail_dlg.lbl_kpi_line1.text()
        detail_dlg.btn_fav.click()
        assert "002281" in fav_mgr.favs
        detail_dlg.btn_link.click()
        assert linked == [("002281", "光迅科技")]
    finally:
        detail_dlg.close()

    # 测试 StockCatchDialog 同步留强股到自选重点池（注入隔离后的 engine 到全局单例后恢复）
    prev_inst = CatcherAlignmentEngine._instance
    CatcherAlignmentEngine._instance = eng
    catch_dlg = StockCatchDialog(lambda _d, _t, _i: "承接确认", str(tmp_path / "sc.json"), None)
    try:
        fav_mgr2 = _FakeFavMgr()
        added = catch_dlg.sync_strong_to_global_favorites(favorite_manager=fav_mgr2, min_gradient=3)
        assert added == 1
        assert "002281" in fav_mgr2.favs
        assert "002281" in catch_dlg.model.global_favorites
    finally:
        CatcherAlignmentEngine._instance = prev_inst
        catch_dlg.close()


def test_alert_notifier_voice_branches_for_catcher_and_rotation_pure_chinese(monkeypatch):
    import re
    from ats.alert_notifier import get_alert_notifier

    app = _get_app()
    notifier = get_alert_notifier()
    notifier._is_shutdown = False
    notifier._shutting_down = False
    notifier._voice_stop_event.clear()

    spoken = []
    monkeypatch.setattr(notifier, "_speak_text", lambda txt, **_kw: spoken.append(txt))
    monkeypatch.setattr(notifier, "is_voice_enabled", lambda: True)
    monkeypatch.setattr(notifier, "is_toast_enabled", lambda: False)

    cases = [
        ("潮汐捕手", "光迅科技", "002281", "第一时间挖掘，光迅科技晋级G3 共振确认，所属芯片板块强度78，共振潮汐·热榜，现价42.00元，涨幅+6.5%"),
        ("潮汐捕手", "光迅科技", "002281", "多维共振升级，光迅科技升至G4 主升领涨，潮汐·热榜·突击，累计浮盈+12.5%，芯片板块强度82，🔥主升盈利"),
        ("多日捕手", "光迅科技", "002281", "多日主升持续跟踪第3日，光迅科技(002281)，累计浮盈+15.0%，今日涨幅+6.8%，所属CPO板块强度78，信号梯度G4 主升领涨，🔥主升盈利"),
        ("多日捕手", "光迅科技", "002281", "去弱淘汰预警，光迅科技(002281)由G3 共振确认转弱跌出留强池，原因板块走弱，当前累计浮盈-4.5%，回撤8.0%，注意锁盈防守"),
        ("潮汐板块轮转", "板块轮转·算力", "300502", "【板块轮转】新主线:算力 | 强度84 | 算力替代医药成为新主线 | 仅供人工观察"),
    ]
    for src, name, code, reason in cases:
        notifier._is_busy = False
        notifier._queue_callback_scheduled = False
        notifier._notify_queue.clear()
        notifier.notify_special_signal(
            code=code, name=name, reason=reason, score=90.0, source=src, alert_only=True, is_force=True,
        )
        app.processEvents()

    assert len(spoken) == len(cases)
    for txt in spoken:
        assert "_" not in txt
        assert not re.search(r"[a-zA-Z]", txt), f"包含英文: {txt}"
        assert "卖一有量" not in txt, f"误落入旧汐分支: {txt}"
        assert len(txt) > 25, f"被异常截断: {txt}"

    # 确认旧版潮汐影子确认仍走精简止损播报
    notifier._is_busy = False
    notifier._queue_callback_scheduled = False
    notifier._notify_queue.clear()
    notifier.notify_special_signal(
        code="688702",
        name="盛科通信",
        reason="潮汐影子确认 | 现价165.00 | 观察带163.00~166.50 | 失效<161.00 | 仅供人工观察",
        score=90.0,
        source="潮汐捕手",
        alert_only=True,
        is_force=True,
    )
    app.processEvents()
    assert len(spoken) == len(cases) + 1
    assert spoken[-1] == "潮汐，盛科通信，现价165.00，止损161.00"


def test_stock_catch_rank_at_slot_matches_timeline_and_mainboard_limit_up_fairness():
    from ats.fusion.tide_discovery import stock_catch_rank_at_slot

    frame = {
        "latest": 1,
        "codes": ("002281", "300502"),
        "stock_score": np.array([[68.0, 68.0], [68.0, 68.0]], dtype=np.float32),
        "stock_structure": np.array([[68.0, 68.0], [68.0, 68.0]], dtype=np.float32),
        "stock_timing": np.array([[68.0, 68.0], [68.0, 68.0]], dtype=np.float32),
        "prices": np.array([[80.0, 190.0], [88.0, 200.0]], dtype=np.float32),
        "cum_strength": np.array([[2.0, 2.0], [2.5, 2.5]], dtype=np.float32),
        "day_pct_stock": np.array([[4.0, 4.0], [10.0, 10.5]], dtype=np.float32),
        "vwap_bias_stock": np.array([[0.5, 0.5], [1.2, 1.2]], dtype=np.float32),
        "stock_tier": np.array([[2, 2], [2, 2]], dtype=np.uint8),
        "stock_first": np.array([[0, 0], [0, 0]], dtype=np.int16),
    }
    rankings, _, _ = stock_catch_timeline(frame, limit=10)
    for s in (0, 1):
        single = stock_catch_rank_at_slot(frame, s, limit=10)
        assert list(single) == list(rankings[s])
    # slot 1 上同分同相对强度下，主板 10% 涨停 002281 应获公平加分并优于 300502 的 +10.5%
    assert rankings[1][0] == 0


def test_sync_external_pillars_no_double_overwrite_and_updates_history_from_market_df(tmp_path):
    import pandas as pd

    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "sync.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))

    # 昨日跟踪股 002281 基准价 40.0
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-01", ts=now - 86400,
        price=40.0, day_pct=5.0, sector="光通信", sector_follow_strength=78.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    # 账本内存在另一只 stale 股 000999，其行 trade_date 为昨日应被拦截
    ledger.upsert_observation(
        code="000999", name="旧股", day="2026-12-01", ts=now - 86400,
        price=10.0, day_pct=3.0, sector="其他", sector_follow_strength=55.0,
        sources=["tide"], gradient=2, gradient_label="G2 板块跟强", strong_keep=True,
    )

    df = pd.DataFrame(
        {
            "trade": [44.0, 9.2],
            "changepercent": [10.0, -5.0],
            "trade_date": [today, "2026-12-01"],
            "ts": [now, now],
        },
        index=["002281", "000999"],
    )
    res = eng.sync_external_pillars(now=now, day=today, allow_disk_hot_pool=False, market_df=df)

    it_2281 = eng.ledger.get("002281")
    assert it_2281 is not None
    assert it_2281.last_seen_price == pytest.approx(44.0)
    assert it_2281.cum_return_pct == pytest.approx(10.0, abs=0.1)
    assert eng.get_stock_alignment("002281")["cum_return_pct"] == pytest.approx(10.0, abs=0.1)
    assert any(tr.get("code") == "002281" and tr.get("is_new_multiday_carry_today") for tr in res["stock_transitions"])

    # 昨日 trade_date 行不得覆盖今天价
    assert eng.ledger.get("000999").last_seen_price == pytest.approx(10.0)


def test_catcher_detail_dialog_preserves_g0_and_high_profit_pullback_tolerance(tmp_path):
    from ats.ui.catcher_stock_detail_dialog import CatcherTrackDetailDialog

    _get_app()
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "hp_tol.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    now = time.time()

    # 1. 验证高浮盈(+25%)股温和洗盘回撤(-7%)不误出留强池
    ledger.upsert_observation(
        code="688629", name="华丰科技", day="2026-12-01", ts=now - 172800,
        price=10.0, day_pct=10.0, sector="高速连接器", sector_follow_strength=80.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    ledger.upsert_observation(
        code="688629", name="华丰科技", day="2026-12-02", ts=now - 86400,
        price=12.5, day_pct=25.0, sector="高速连接器", sector_follow_strength=82.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    trans = ledger.update_prices_only(
        "2026-12-03", now,
        {"688629": {"price": 11.625, "pct": -7.0, "vwap_bias": -0.3, "sector": "高速连接器", "sector_follow_strength": 62.0, "broken": False}},
    )
    it_hf = ledger.get("688629")
    assert it_hf.cum_return_pct == pytest.approx(16.25, abs=0.1)
    assert it_hf.drawdown_from_peak_pct == pytest.approx(7.0, abs=0.1)
    assert it_hf.strong_keep is True and it_hf.gradient >= 2
    assert not any(t.get("evicted_from_strong") for t in trans)

    # 2. 验证详情弹窗渲染 G0 不会误显示为 G1
    ledger.upsert_observation(
        code="000777", name="淘汰股", day="2026-12-03", ts=now,
        price=9.0, day_pct=-6.0, sector="其他", sector_follow_strength=20.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False, broken=True,
    )
    dlg = CatcherTrackDetailDialog("000777", engine=eng)
    try:
        assert dlg.table.rowCount() == 1
        assert "G0" in dlg.table.item(0, 4).text()
    finally:
        dlg.close()


def test_evaluate_stock_ebb_two_levels_and_no_false_positive_on_uptrend():
    from ats.fusion.catcher_alignment import evaluate_stock_ebb

    # 1. 主升洗盘未破均线 -> 零误报 (ebb_level == 0)
    lvl0, lbl0, rsn0 = evaluate_stock_ebb(
        day_pct=6.8, vwap_bias=1.2, structure=62.0, timing=45.0,
        stock_tier=2, stock_phase=2, sector_follow_strength=75.0, sector_vwap_bias=0.8,
        drawdown_from_peak_pct=2.0, intraday_pullback_pct=1.8,
    )
    assert lvl0 == 0 and lbl0 == "" and rsn0 == ""

    # 2. 高位破均+构序转弱 (类似 12-04 早盘拐点) -> 一级黄灯预警 (ebb_level == 1)
    lvl1, lbl1, rsn1 = evaluate_stock_ebb(
        day_pct=-1.5, vwap_bias=-1.3, structure=40.0, timing=28.0,
        stock_tier=6, stock_phase=3, sector_follow_strength=55.0, sector_vwap_bias=0.1,
        drawdown_from_peak_pct=4.5, intraday_pullback_pct=3.2,
    )
    assert lvl1 == 1 and "退潮预警" in lbl1 and "均" in rsn1 and "_" not in rsn1

    # 3. 破均线且结构破位 (tier=5/phase=4 或深跌破均) -> 二级红灯破位 (ebb_level == 2)
    lvl2, lbl2, rsn2 = evaluate_stock_ebb(
        day_pct=-5.8, vwap_bias=-2.8, structure=22.0, timing=18.0,
        stock_tier=5, stock_phase=4, sector_follow_strength=22.0, sector_vwap_bias=-1.4,
        drawdown_from_peak_pct=8.5, intraday_pullback_pct=6.1,
    )
    assert lvl2 == 2 and "退潮破位" in lbl2 and "结构破位" in rsn2 and "_" not in rsn2


def test_sector_rotation_tracker_independent_sector_ebb_without_new_leader():
    tracker = SectorRotationTracker(confirm_ticks=2, cooldown_sec=300.0)
    base_ts = 1796600000.0
    # 建立强势主线光通信 (强度 78)
    s_strong = [
        {"sector": "光通信", "score": 82.0, "tier": 2, "peers": 8, "follow_strength": 78.0, "vwap_bias": 1.6, "day_pct": 4.2, "lead_code": "002281", "lead_name": "光迅科技", "lead_pct": 8.0, "lead_px": 125.0},
        {"sector": "算力", "score": 60.0, "tier": 3, "peers": 5, "follow_strength": 55.0, "vwap_bias": 0.4, "day_pct": 1.5, "lead_code": "300502", "lead_name": "新易盛", "lead_pct": 3.0, "lead_px": 220.0},
    ]
    assert tracker.step("2026-12-04", base_ts, s_strong) == []
    tracker.step("2026-12-04", base_ts + 20, s_strong)

    # 无新主线接力（全市场普跌），光通信连续两帧骤降至降温/失效 -> 必须独立触发 SECTOR_EBB
    s_weak = [
        {"sector": "银行", "score": 45.0, "tier": 3, "peers": 4, "follow_strength": 42.0, "vwap_bias": -0.2, "day_pct": -0.3, "lead_code": "600000", "lead_name": "浦发银行", "lead_pct": 0.5, "lead_px": 10.0},
        {"sector": "光通信", "score": 25.0, "tier": 5, "peers": 2, "follow_strength": 24.0, "vwap_bias": -1.6, "day_pct": -3.8, "lead_code": "002281", "lead_name": "光迅科技", "lead_pct": -5.0, "lead_px": 115.0},
    ]
    assert tracker.step("2026-12-04", base_ts + 40, s_weak) == []
    evts = tracker.step("2026-12-04", base_ts + 60, s_weak)
    ebb_evts = [e for e in evts if e["kind"] == "SECTOR_EBB"]
    assert len(ebb_evts) == 1
    assert ebb_evts[0]["new_sector"] == "光通信"
    assert "主线退潮警报" in ebb_evts[0]["message"]


def test_group_ebb_and_watched_stocks_broadcast_pure_chinese_and_locate(monkeypatch, tmp_path):
    import re
    from ats.alert_notifier import activate_and_locate_target_window, get_alert_notifier

    app = _get_app()
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "g_ebb.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))

    # 3 只关注强股（光迅、天孚、盛科）即使分属不同子板块标签，在 watched_codes 中同步破均转弱 -> 触发 GROUP_EBB_WARN
    frame = {
        "day": today,
        "codes": ("002281", "300394", "688702"),
        "names": ("光迅科技", "天孚通信", "盛科通信"),
        "sectors": ("量子科技", "光模块", "网络安全"),
        "groups": (np.array([0], dtype=np.int32), np.array([1], dtype=np.int32), np.array([2], dtype=np.int32)),
        "stock_ids": np.array([0, 1, 2], dtype=np.int32),
        "sector_ids": np.array([0, 1, 2], dtype=np.int32),
        "latest": 1,
        "prices": np.array([[120.0, 150.0, 230.0], [111.0, 140.0, 221.0]], dtype=np.float32),
        "day_pct_stock": np.array([[1.0, 1.0, 1.0], [-5.8, -6.2, -3.5]], dtype=np.float32),
        "vwap_bias_stock": np.array([[0.3, 0.2, 0.1], [-2.8, -3.1, -2.0]], dtype=np.float32),
        "cum_strength": np.array([[0.5, 0.4, 0.3], [-2.5, -2.9, -1.8]], dtype=np.float32),
        "stock_score": np.array([[55.0, 52.0, 50.0], [20.0, 18.0, 25.0]], dtype=np.float32),
        "stock_structure": np.array([[52.0, 50.0, 48.0], [20.0, 18.0, 26.0]], dtype=np.float32),
        "stock_timing": np.array([[50.0, 48.0, 45.0], [18.0, 16.0, 22.0]], dtype=np.float32),
        "stock_tier": np.array([[2, 2, 2], [5, 5, 5]], dtype=np.uint8),
        "stock_phase": np.array([[2, 2, 2], [4, 4, 4]], dtype=np.uint8),
        "stock_first": np.array([[0, 0, 0], [0, 0, 0]], dtype=np.int16),
        "sector_score": np.array([[65.0, 62.0, 60.0], [22.0, 20.0, 25.0]], dtype=np.float32),
        "sector_tier": np.array([[2, 2, 2], [5, 5, 5]], dtype=np.uint8),
        "sector_peers": np.array([[6, 6, 5], [2, 1, 2]], dtype=np.int16),
        "sector_follow": np.array([[True, True, True], [False, False, False]], dtype=bool),
        "day_pct": np.array([[1.5, 1.2, 1.0], [-3.2, -3.5, -2.8]], dtype=np.float32),
        "vwap_bias": np.array([[0.8, 0.6, 0.5], [-1.5, -1.8, -1.2]], dtype=np.float32),
        "sector_lead": np.array([[0, 1, 2], [0, 1, 2]], dtype=np.int32),
    }
    res = eng.update_tide_frame(
        frame, 1, now=now, allow_disk_hot_pool=False,
        watched_codes={"002281", "300394", "688702"},
    )
    ebbs = res.get("ebb_events") or []
    assert any(e["kind"] == "GROUP_EBB_WARN" and e["count"] == 3 for e in ebbs)

    # 通过真实 AlertNotifier 验证纯中文播报 + 跳转定位 MarketTideDialog
    notifier = get_alert_notifier()
    notifier._is_shutdown = False
    notifier._shutting_down = False
    notifier._voice_stop_event.clear()
    spoken = []
    monkeypatch.setattr(notifier, "_speak_text", lambda txt, **_kw: spoken.append(txt))
    monkeypatch.setattr(notifier, "is_voice_enabled", lambda: True)
    monkeypatch.setattr(notifier, "is_toast_enabled", lambda: False)

    bc = CatcherBroadcaster(notifier_provider=lambda: notifier, bypass_session_check=True)
    notifier._is_busy = False
    notifier._queue_callback_scheduled = False
    notifier._notify_queue.clear()
    sent = bc.process_updates([], [], eng, ebb_events=[ebbs[0]], now=now, is_force=True)
    app.processEvents()
    assert len(sent) == 1 and sent[0]["kind"] == "GROUP_EBB_WARN"
    assert len(spoken) == 1
    assert "群体退潮" in spoken[0] and "_" not in spoken[0]
    assert not re.search(r"[a-zA-Z]", spoken[0]), f"含英文: {spoken[0]}"

    called = []
    class _FakeTideDlg:
        def isVisible(self):
            return True
        def locate_stock_in_table(self, code, auto_popup=False, reason=""):
            called.append((code, reason))
    _FakeTideDlg.__name__ = "MarketTideDialog"
    activate_and_locate_target_window(_FakeTideDlg(), code="002281", reason=sent[0]["reason"], source="潮汐退潮预警")
    assert len(called) == 1 and called[0][0] == "002281"


def test_broadcaster_ebb_early_upgrades_to_break_without_duplicate_evict(tmp_path):
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "upg_ebb.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    captured = []

    class _FakeNotifier:
        _notify_queue = ()
        def notify_special_signal(self, **kwargs):
            captured.append(kwargs)
            return True

    bc = CatcherBroadcaster(notifier_provider=lambda: _FakeNotifier(), bypass_session_check=True)
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-03", ts=now - 86400,
        price=120.0, day_pct=6.8, sector="光通信", sector_follow_strength=76.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )

    # 1. t=0 先发一级黄灯锁盈预警
    s1 = bc.process_updates(
        [], [], eng,
        ebb_events=[{
            "kind": "EBB_EARLY_WARN", "code": "002281", "name": "光迅科技",
            "day": today, "ts": now, "vwap_bias": -1.3, "day_pct": -1.5, "ebb_reason": "高位破均-1.3%·构序转弱",
        }],
        now=now,
    )
    assert len(s1) == 1 and s1[0]["kind"] == "EBB_EARLY_WARN"

    # 2. t+60s 恶化为二级红灯破位，且伴随 G3->G0 淘汰跃迁：红灯立即升级播报，同周期去重跳过 WEAK_EVICT_WARN
    _, trans_evict = ledger.upsert_observation(
        code="002281", name="光迅科技", day=today, ts=now + 60,
        price=111.8, day_pct=-6.8, sector="光通信", sector_follow_strength=22.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False, broken=True,
    )
    s2 = bc.process_updates(
        [], [trans_evict], eng,
        ebb_events=[{
            "kind": "EBB_BREAK_WARN", "code": "002281", "name": "光迅科技",
            "day": today, "ts": now + 60, "vwap_bias": -4.2, "day_pct": -6.8, "ebb_reason": "破均线-4.2%·结构破位",
        }],
        now=now + 60,
    )
    assert [x["kind"] for x in s2] == ["EBB_BREAK_WARN"]
    assert "退潮破位警报" in captured[-1]["reason"]


def test_multiday_replay_test_alert_triggers_ebb_warning_on_selected_stocks(tmp_path, monkeypatch):
    from ats.ui.market_tide_dialog import MarketTideDialog
    import ats.alert_notifier as an_mod

    _get_app()
    captured = []

    class _FakeNotifier:
        _notify_queue = ()
        def notify_special_signal(self, **kwargs):
            captured.append(kwargs)
            return True

    class _DummySource:
        root = None
        path = None
        include_industry = True
        enable_tdx = False
        memory_cache_provider = None
        def available_days(self):
            return ("2026-12-04",)
        def refresh(self, day="", frame=None, force_snapshot=False):
            return ("2026-12-04",), frame
        def release_memory(self):
            pass

    monkeypatch.setattr(an_mod.AlertNotifier, "get_instance", staticmethod(lambda: _FakeNotifier()))
    dlg = MarketTideDialog(source=_DummySource(), config_storage_path=str(tmp_path / "mt_ebb.json"))
    try:
        dlg.voice_alert_btn.setChecked(True)
        dlg.plot.selected_stocks = [0, 1]
        d = {
            "day": "2026-12-04",
            "codes": ("002281", "300394"),
            "names": ("光迅科技", "天孚通信"),
            "sectors": ("光通信",),
            "prices": np.array([[120.0, 160.0], [112.0, 144.0]], dtype=np.float32),
            "day_pct_stock": np.array([[1.0, 2.0], [-6.5, -8.2]], dtype=np.float32),
            "vwap_bias_stock": np.array([[0.4, 0.6], [-4.1, -5.0]], dtype=np.float32),
            "stock_structure": np.array([[55.0, 58.0], [18.0, 16.0]], dtype=np.float32),
            "stock_timing": np.array([[45.0, 48.0], [16.0, 17.0]], dtype=np.float32),
            "stock_tier": np.array([[2, 2], [5, 5]], dtype=np.uint8),
            "stock_phase": np.array([[2, 2], [4, 4]], dtype=np.uint8),
        }
        assert dlg._maybe_trigger_multiday_test_alert(d, 1) is True
        assert len(captured) == 1
        assert captured[0]["source"] == "潮汐退潮预警"
        assert "群体退潮" in captured[0]["reason"]
        assert captured[0]["silent"] is False
    finally:
        dlg.close()


def test_daily_ebb_persists_and_review_export_utf8_no_bom(tmp_path):
    import codecs
    from ats.fusion.catcher_alignment import compute_ebb_attribution

    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    d1 = "2026-12-03"
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "review_ledger.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    # 先放入强势留强股（300308）与首日强股（002281）
    ledger.upsert_observation(
        code="300308", name="中际旭创", day=d1, ts=now - 86400,
        price=100.0, day_pct=6.5, sector="光通信", sector_follow_strength=84.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    ledger.upsert_observation(
        code="002281", name="光迅科技", day=d1, ts=now - 86400,
        price=100.0, day_pct=5.2, sector="光通信", sector_follow_strength=80.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )

    # 今日盘中 002281 走弱破位（120 -> 114 -> 108）
    ledger.upsert_observation(
        code="002281", name="光迅科技", day=today, ts=now,
        price=114.0, day_pct=-2.8, sector="光通信", sector_follow_strength=32.0,
        sources=["tide"], gradient=1, gradient_label="G1 首现观察", strong_keep=False,
    )
    drec = ledger.get("002281").daily_history[today]
    drec["ebb_level"] = 2
    drec["ebb_label"] = "🔴退潮破位"
    drec["ebb_reason"] = "破均线-3.8%·结构破位"
    drec["first_ebb_price"] = 120.0
    drec["first_ebb_time"] = "10:41"
    it_opt = ledger.get("002281")
    it_opt.ebb_level = 2
    it_opt.ebb_label = "🔴退潮破位"
    it_opt.ebb_reason = "破均线-3.8%·结构破位"

    # 后续价格持续走低走 update_prices_only 与 upsert_observation 覆盖，不得丢失当日退潮记录
    ledger.update_prices_only(
        today, now + 120,
        {
            "300308": {"price": 112.0, "pct": 7.5, "vwap_bias": 2.4, "sector": "光通信", "sector_follow_strength": 85.0},
            "002281": {"price": 108.0, "pct": -6.2, "vwap_bias": -4.5, "sector": "光通信", "sector_follow_strength": 28.0, "broken": True},
        },
    )
    ledger.upsert_observation(
        code="002281", name="光迅科技", day=today, ts=now + 180,
        price=108.0, day_pct=-6.2, sector="光通信", sector_follow_strength=28.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False, broken=True,
    )

    persisted_drec = ledger.get("002281").daily_history[today]
    assert int(persisted_drec["ebb_level"]) == 2
    assert persisted_drec["first_ebb_price"] == 120.0
    assert persisted_drec["first_ebb_time"] == "10:41"
    assert persisted_drec["ebb_avoided_dd_pct"] == 10.0

    attr = compute_ebb_attribution(ledger.get("002281"))
    assert attr["first_ebb_date"] == today
    assert attr["first_ebb_price"] == 120.0
    assert attr["avoided_dd_pct"] == 10.0

    rep = eng.get_review_report(today)
    assert rep["strong_vs_evicted"]["strong"]["count"] == 1
    assert rep["strong_vs_evicted"]["evicted"]["count"] == 1
    assert rep["ebb_attribution"]["ebb_triggered_count"] == 1
    assert rep["ebb_attribution"]["break_warn_count"] == 1
    assert rep["ebb_attribution"]["avg_avoided_dd_pct"] == 10.0

    out = eng.export_review(output_dir=str(tmp_path), day=today)
    csv_p = out["csv_path"]
    md_p = out["md_path"]
    assert os.path.isfile(csv_p) and os.path.isfile(md_p)
    for p in (csv_p, md_p):
        with open(p, "rb") as fb:
            assert fb.read(3) != codecs.BOM_UTF8
        txt = open(p, "r", encoding="utf-8").read()
        assert "002281" in txt and "光迅科技" in txt
    md_txt = open(md_p, "r", encoding="utf-8").read()
    assert "留强池" in md_txt and "退潮识别与锁盈避险归因" in md_txt


def test_detail_dialog_renders_ebb_attribution_and_table_markers(tmp_path):
    from ats.ui.catcher_stock_detail_dialog import CatcherTrackDetailDialog

    _get_app()
    now = time.time()
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "det_ebb.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-03", ts=now - 86400,
        price=100.0, day_pct=6.0, sector="光通信", sector_follow_strength=80.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-04", ts=now,
        price=108.0, day_pct=-4.5, sector="光通信", sector_follow_strength=30.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False, broken=True,
    )
    it = ledger.get("002281")
    it.ebb_level = 2
    it.ebb_label = "🔴退潮破位"
    it.ebb_reason = "破均线-3.8%·结构破位"
    it.daily_history["2026-12-04"].update({
        "ebb_level": 2,
        "ebb_label": "🔴退潮破位",
        "ebb_reason": "破均线-3.8%·结构破位",
        "first_ebb_price": 120.0,
        "first_ebb_time": "10:44",
        "ebb_avoided_dd_pct": 10.0,
    })

    dlg = CatcherTrackDetailDialog("002281", engine=eng)
    try:
        kpi_ebb = dlg.lbl_kpi_ebb.text()
        assert "🔴退潮破位" in kpi_ebb
        assert "120.00" in kpi_ebb
        assert "+10.00%" in kpi_ebb
        assert any(int(pt.get("ebb_level") or 0) == 2 for pt in dlg.curve._points)
        assert dlg.table.item(0, 7).text() == "🔴退潮破位"
    finally:
        dlg.close()


def test_stock_catch_dialog_ebb_filter_and_export_review(tmp_path, monkeypatch):
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    _get_app()
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "sc_ebb.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    ledger.upsert_observation(
        code="300308", name="中际旭创", day=today, ts=now,
        price=140.0, day_pct=6.5, sector="光通信", sector_follow_strength=85.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    ledger.upsert_observation(
        code="002281", name="光迅科技", day=today, ts=now,
        price=108.0, day_pct=-4.8, sector="光通信", sector_follow_strength=32.0,
        sources=["tide"], gradient=1, gradient_label="G1 首现观察", strong_keep=False,
    )
    it_ebb = ledger.get("002281")
    it_ebb.ebb_level = 1
    it_ebb.ebb_label = "🟡退潮预警"
    it_ebb.ebb_reason = "高位破均-1.4%"
    it_ebb.daily_history[today].update({
        "ebb_level": 1, "ebb_label": "🟡退潮预警", "first_ebb_price": 115.0, "first_ebb_time": "10:41", "ebb_avoided_dd_pct": 6.09,
    })

    old_inst = CatcherAlignmentEngine._instance
    CatcherAlignmentEngine._instance = eng
    monkeypatch.setattr(CatcherAlignmentEngine, "get_instance", classmethod(lambda cls: eng))
    dlg = StockCatchDialog(lambda *_a: "", str(tmp_path / "sc_cfg.json"), None)
    try:
        dlg.multiday_button.setChecked(True)
        assert dlg.model.rowCount() == 2

        dlg.ebb_only_button.setChecked(True)
        assert dlg.model.rowCount() == 1
        assert dlg.model.data(dlg.model.index(0, 0)) == "002281"

        res = dlg.export_review_report(output_dir=str(tmp_path / "rep_out"))
        assert os.path.isfile(res["csv_path"])
        assert os.path.isfile(res["md_path"])
        assert "复盘报告已导出" in dlg.status.text()
    finally:
        dlg.close()
        CatcherAlignmentEngine._instance = old_inst


def test_hot_pool_presenter_tide_linkage_displays_ebb_suffix(tmp_path, monkeypatch):
    import ats.ui.hot_pool_presenter as hp_mod

    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "hp_ebb.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    eng.tide_day = today
    eng.tide_ts = now
    eng.tide_stocks = {
        "002281": {"rank": 2, "sector": "光通信", "follow_strength": 34.0},
    }
    eng._alignments = {
        "002281": {
            "code": "002281",
            "gradient_label": "G1 首现观察",
            "sector_follow_strength": 34.0,
            "resonance_badge": "潮汐",
            "ebb_level": 2,
            "ebb_label": "🔴退潮破位",
            "ebb_reason": "破均线-4.2%·结构破位",
        }
    }

    monkeypatch.setattr(CatcherAlignmentEngine, "get_instance", classmethod(lambda cls: eng))
    monkeypatch.setattr(hp_mod, "_tdx_quote_session_active", lambda: True)
    snap = hp_mod.ats_linkage_snapshot(now, today)
    assert snap["tide"]["status"] == "fresh"
    val, detail = hp_mod.linkage_cell(snap, "tide", "002281")
    assert "Top2·光通信(34)" in val
    assert val.endswith("·🔴破位")
    assert "🔴退潮破位" in detail and "破均线-4.2%" in detail


def test_cross_day_resets_stale_ebb_and_recovery_clears_live_warning(tmp_path):
    import pandas as pd

    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    d1 = "2026-12-04"
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "xday_ebb.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    ledger.upsert_observation(
        code="002281", name="光迅科技", day=d1, ts=now - 86400,
        price=110.0, day_pct=-4.5, sector="光通信", sector_follow_strength=32.0,
        sources=["tide"], gradient=2, gradient_label="G2 板块跟强", strong_keep=False,
    )
    it = ledger.get("002281")
    it.ebb_level = 2
    it.ebb_label = "🔴退潮破位"
    it.ebb_reason = "破均线-3.5%·结构破位"
    it.daily_history[d1].update({"ebb_level": 2, "ebb_label": "🔴退潮破位", "first_ebb_price": 115.0})

    # 跨日进入今日首帧：实时状态清空昨日退潮残留，历史日留痕完整保留
    ledger.update_prices_only(
        today, now,
        {"002281": {"price": 112.0, "pct": 1.8, "vwap_bias": 0.4, "sector": "光通信", "sector_follow_strength": 62.0}},
    )
    assert it.ebb_level == 0
    assert it.ebb_label == ""
    assert it.daily_history[d1]["ebb_level"] == 2

    # 盘中跳水触发退潮后，尾盘修复反包高于 VWAP：实时 ebb_level 解除归零
    df_bad = pd.DataFrame(
        [{"name": "光迅科技", "trade": 105.0, "changepercent": -4.2, "high": 112.0, "vwap": 109.5, "trade_date": today, "ts": now + 10}],
        index=["002281"],
    )
    res1 = eng.sync_external_pillars(now=now + 10, day=today, allow_disk_hot_pool=False, market_df=df_bad)
    assert any(e["kind"] == "EBB_BREAK_WARN" and e["code"] == "002281" for e in res1["ebb_events"])
    assert ledger.get("002281").ebb_level == 2

    df_rec = pd.DataFrame(
        [{"name": "光迅科技", "trade": 114.5, "changepercent": 3.5, "high": 115.0, "vwap": 111.0, "trade_date": today, "ts": now + 60}],
        index=["002281"],
    )
    eng.sync_external_pillars(now=now + 60, day=today, allow_disk_hot_pool=False, market_df=df_rec)
    assert ledger.get("002281").ebb_level == 0
    assert ledger.get("002281").ebb_label == ""
    assert ledger.get("002281").daily_history[today]["ebb_level"] == 2


def test_sync_external_pillars_without_tide_window_triggers_ebb_and_group_warn(tmp_path):
    import pandas as pd

    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "ext_ebb.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    eng.tide_sectors["光通信"] = {"sector": "光通信", "follow_strength": 32.0, "vwap_bias": -1.5}
    ledger.upsert_observation(
        code="002281", name="光迅科技", day="2026-12-03", ts=now - 86400,
        price=120.0, day_pct=5.0, sector="光通信", sector_follow_strength=78.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )

    df_fresh = pd.DataFrame(
        [
            {"name": "光迅科技", "trade": 113.0, "changepercent": -3.8, "high": 120.0, "vwap": 117.5, "trade_date": today, "ts": now},
            {"name": "天孚通信", "trade": 148.0, "changepercent": -4.6, "high": 158.0, "vwap": 154.5, "trade_date": today, "ts": now},
        ],
        index=["002281", "300394"],
    )
    res = eng.sync_external_pillars(
        now=now, day=today, allow_disk_hot_pool=False, market_df=df_fresh, watched_codes={"002281", "300394"},
    )
    kinds = {e["kind"] for e in res["ebb_events"]}
    assert "EBB_BREAK_WARN" in kinds
    assert "GROUP_EBB_WARN" in kinds
    assert ledger.get("002281").daily_history[today].get("first_ebb_price") == 113.0

    # 陈旧日期或超时 ts 必须被门禁拦截，绝不伪造退潮警报
    df_stale = pd.DataFrame(
        [
            {"name": "光迅科技", "trade": 100.0, "changepercent": -8.0, "high": 115.0, "vwap": 110.0, "trade_date": "2026-12-01", "ts": now - 700},
            {"name": "天孚通信", "trade": 130.0, "changepercent": -8.0, "high": 150.0, "vwap": 145.0, "trade_date": today, "ts": now - 700},
        ],
        index=["002281", "300394"],
    )
    res_stale = eng.sync_external_pillars(
        now=now, day=today, allow_disk_hot_pool=False, market_df=df_stale, watched_codes={"300394"},
    )
    assert res_stale["ebb_events"] == []


def test_telemetry_latency_and_path_adaptation_no_bare_file_root(tmp_path, monkeypatch):
    import sys
    import pathlib
    import ats.fusion.catcher_alignment as ca_mod
    import ats.fusion.catcher_backfill as cb_mod
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster

    # 验证核心模块已清除裸 __file__ 路径推导
    for mod_path in (
        pathlib.Path(ca_mod.__file__),
        pathlib.Path(cb_mod.__file__),
    ):
        assert "__file__" not in mod_path.read_text(encoding="utf-8")

    fake_root = str(tmp_path / "frozen_app_root")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("sys_utils.get_app_root", lambda: fake_root)
    monkeypatch.setattr("sys_utils.safe_resolve_path", lambda p: str(p))
    assert ca_mod._resolve_app_root() == fake_root
    assert cb_mod._default_hot_pool_dir().startswith(fake_root)

    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "tel.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    frame = {
        "day": today,
        "codes": ("002281",),
        "names": ("光迅科技",),
        "sectors": ("光通信",),
        "groups": (np.array([0], dtype=np.int32),),
        "minutes": np.array([585], dtype=np.int32),
        "prices": np.array([[120.0]], dtype=np.float32),
        "day_pct_stock": np.array([[5.2]], dtype=np.float32),
        "vwap_bias_stock": np.array([[1.2]], dtype=np.float32),
        "stock_score": np.array([[78.0]], dtype=np.float32),
        "stock_structure": np.array([[72.0]], dtype=np.float32),
        "stock_timing": np.array([[68.0]], dtype=np.float32),
        "stock_tier": np.array([[2]], dtype=np.uint8),
        "stock_phase": np.array([[2]], dtype=np.uint8),
        "open_low_stock": np.array([[1]], dtype=np.uint8),
        "sector_score": np.array([[80.0]], dtype=np.float32),
        "sector_tier": np.array([[2]], dtype=np.uint8),
        "sector_peers": np.array([[6]], dtype=np.int16),
        "sector_follow": np.array([[True]], dtype=bool),
        "day_pct": np.array([[3.4]], dtype=np.float32),
        "vwap_bias": np.array([[1.1]], dtype=np.float32),
        "sector_lead": np.array([[0]], dtype=np.int32),
    }
    eng.update_tide_frame(frame, 0, now=now)
    tel = eng.get_telemetry(now=now)
    assert tel["frame_latency_ms"]["count"] == 1
    assert tel["frame_latency_ms"]["p95"] >= 0.0
    assert tel["counts"]["tide_frames"] == 1
    assert tel["pillar_freshness"]["tide"]["fresh"] is True
    assert "reports" in tel["paths"]["reports_dir"]

    class _FakeNotifier:
        _notify_queue = ()
        def notify_special_signal(self, **_kw):
            return True

    bc = CatcherBroadcaster(notifier_provider=lambda: _FakeNotifier(), bypass_session_check=True)
    bc.process_updates(
        [], [], eng,
        ebb_events=[{"kind": "EBB_EARLY_WARN", "code": "002281", "name": "光迅科技", "day": today, "ts": now, "vwap_bias": -1.3, "day_pct": -1.5, "ebb_reason": "破均转弱"}],
        now=now,
    )
    b_tel = bc.get_telemetry()
    assert b_tel["channel_counts"].get("EBB_EARLY_WARN") == 1
    assert b_tel["total_broadcasts"] == 1


def test_four_boards_ebb_alignment_consistency(tmp_path, monkeypatch):
    import ats.ui.hot_pool_presenter as hp_mod
    from ats.ui.catcher_stock_detail_dialog import CatcherTrackDetailDialog

    _get_app()
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "cons.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    ledger.upsert_observation(
        code="002281", name="光迅科技", day=today, ts=now,
        price=112.0, day_pct=-4.8, sector="光通信", sector_follow_strength=32.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False, broken=True,
    )
    it = ledger.get("002281")
    it.ebb_level = 2
    it.ebb_label = "🔴退潮破位"
    it.ebb_reason = "破均线-4.2%·结构破位"
    eng.tide_day = today
    eng.tide_ts = now
    eng.tide_stocks = {"002281": {"rank": 1, "sector": "光通信", "follow_strength": 32.0}}

    al = eng.get_stock_alignment("002281")
    rows = eng.get_tracked_rows()
    assert al["ebb_label"] == "🔴退潮破位"
    assert rows[0]["ebb_label"] == "🔴退潮破位"

    dlg = CatcherTrackDetailDialog("002281", engine=eng)
    try:
        assert "🔴退潮破位" in dlg.lbl_kpi_ebb.text()
    finally:
        dlg.close()

    monkeypatch.setattr(CatcherAlignmentEngine, "get_instance", classmethod(lambda cls: eng))
    monkeypatch.setattr(hp_mod, "_tdx_quote_session_active", lambda: True)
    snap = hp_mod.ats_linkage_snapshot(now, today)
    val, detail = hp_mod.linkage_cell(snap, "tide", "002281")
    assert val.endswith("·🔴破位")
    assert "破均线-4.2%·结构破位" in detail


def test_is_lu_10_bonus_applies_to_tier4_and_fast_board_enters_ledger(tmp_path):
    from ats.fusion.tide_discovery import stock_catch_rank_at_slot

    # stock_tier == 4 的主板 10% 涨停股 000521 必须拿到 +5.0 公平加分并排在 +10.2% 创业板之前
    frame = {
        "latest": 0,
        "codes": ("300999", "000521"),
        "stock_score": np.array([[68.0, 68.0]], dtype=np.float32),
        "stock_structure": np.array([[68.0, 68.0]], dtype=np.float32),
        "stock_timing": np.array([[68.0, 68.0]], dtype=np.float32),
        "prices": np.array([[22.0, 8.80]], dtype=np.float32),
        "cum_strength": np.array([[2.2, 2.2]], dtype=np.float32),
        "day_pct_stock": np.array([[10.2, 10.0]], dtype=np.float32),
        "vwap_bias_stock": np.array([[0.8, 0.0]], dtype=np.float32),
        "stock_tier": np.array([[2, 4]], dtype=np.uint8),
        "stock_first": np.array([[0, 0]], dtype=np.int16),
    }
    rankings, _, _ = stock_catch_timeline(frame, limit=10)
    single = stock_catch_rank_at_slot(frame, 0, limit=10)
    assert list(rankings[0]) == [1, 0]
    assert list(single) == [1, 0]

    # 一字板/秒板 (vb=0.0, stock_tier=4, pct=10.0) 在板块强度达标时不得被 vb>=0.5 挡在 G1
    g, lbl, keep, _ = classify_signal_gradient(
        code="000521",
        sector_follow_strength=56.0,
        resonance_count=1,
        day_pct=10.0,
        vwap_bias=0.0,
        stock_tier=4,
    )
    assert g >= 2 and keep is True and "G" in lbl

    # 验证通过 CatcherAlignmentEngine 一字/秒板可成功进入多日账本
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "fast_board.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    eng.update_tide_frame(
        {
            "day": today,
            "latest": 0,
            "codes": ("000521",),
            "names": ("长虹美菱",),
            "sectors": ("数字经济",),
            "groups": (np.array([0], dtype=np.int32),),
            "minutes": np.array([574], dtype=np.int16),
            "prices": np.array([[8.80]], dtype=np.float32),
            "day_pct_stock": np.array([[10.0]], dtype=np.float32),
            "vwap_bias_stock": np.array([[0.0]], dtype=np.float32),
            "cum_strength": np.array([[3.2]], dtype=np.float32),
            "stock_score": np.array([[76.0]], dtype=np.float32),
            "stock_structure": np.array([[75.0]], dtype=np.float32),
            "stock_timing": np.array([[72.0]], dtype=np.float32),
            "stock_tier": np.array([[4]], dtype=np.uint8),
            "stock_phase": np.array([[5]], dtype=np.uint8),
            "stock_first": np.array([[0]], dtype=np.int16),
            "open_low_stock": np.array([[1]], dtype=np.uint8),
            "sector_score": np.array([[62.0]], dtype=np.float32),
            "sector_tier": np.array([[2]], dtype=np.uint8),
            "sector_peers": np.array([[6]], dtype=np.int16),
            "sector_follow": np.array([[True]], dtype=bool),
            "day_pct": np.array([[2.8]], dtype=np.float32),
            "vwap_bias": np.array([[0.9]], dtype=np.float32),
            "sector_lead": np.array([[0]], dtype=np.int32),
        },
        0,
        now=now,
        allow_disk_hot_pool=False,
    )
    it = ledger.get("000521")
    assert it is not None and it.strong_keep is True and it.gradient >= 2


def test_four_window_budget_prevents_1130_pm_burn_and_allows_late_top1(tmp_path):
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "buckets.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    # 1. 验证 slot=120 (11:30 / 690m) 仍属于上午桶1而非下午
    b_1130, is_pm_1130 = eng._resolve_budget_bucket(120, np.array([690] * 121))
    b_1300, is_pm_1300 = eng._resolve_budget_bucket(121, np.array([780] * 122))
    assert b_1130 == 1 and is_pm_1130 is False
    assert b_1300 == 2 and is_pm_1300 is True
    assert eng._resolve_budget_bucket(120, None) == (1, False)
    assert eng._resolve_budget_bucket(121, None) == (2, True)

    # 2. 桶0 (09:40, 580m) 即使已用满全部名额，10:20 (桶1) 与 13:15 (桶2) 的 Top 1 强股仍应成功入池
    codes = tuple(f"600{i:03d}" for i in range(12))
    names = tuple(f"测试{i}" for i in range(12))
    # 3 个时段槽：580m (桶0), 620m (桶1), 795m (桶2)
    minutes = np.array([580, 620, 795], dtype=np.int16)
    n_stk = len(codes)
    prices = np.full((3, n_stk), 10.0, dtype=np.float32)
    pct = np.full((3, n_stk), 0.2, dtype=np.float32)
    vb = np.full((3, n_stk), 0.1, dtype=np.float32)
    cum = np.full((3, n_stk), 0.2, dtype=np.float32)
    score = np.full((3, n_stk), 40.0, dtype=np.float32)
    tier = np.full((3, n_stk), 3, dtype=np.uint8)
    phase = np.full((3, n_stk), 2, dtype=np.uint8)
    first = np.full((3, n_stk), -1, dtype=np.int16)

    # 桶0 (s=0)：0..9 共10只全部拉升，撑满桶0配额
    pct[0, :10] = 6.5
    vb[0, :10] = 1.6
    cum[0, :10] = 2.8
    score[0, :10] = 80.0
    tier[0, :10] = 2
    first[0, :10] = 0
    # 桶1 (s=1)：股10 成为 Top 1
    pct[1, 10] = 9.9
    vb[1, 10] = 2.1
    cum[1, 10] = 4.5
    score[1, 10] = 92.0
    tier[1, 10] = 2
    first[1, 10] = 1
    # 桶2 (s=2)：股11 成为 Top 1
    pct[2, 11] = 10.0
    vb[2, 11] = 1.8
    cum[2, 11] = 4.8
    score[2, 11] = 95.0
    tier[2, 11] = 2
    first[2, 11] = 2

    frame = {
        "day": today,
        "codes": codes,
        "names": names,
        "sectors": ("主线测试",),
        "groups": (np.arange(n_stk, dtype=np.int32),),
        "stock_ids": np.arange(n_stk, dtype=np.int32),
        "sector_ids": np.zeros(n_stk, dtype=np.int32),
        "latest": 2,
        "minutes": minutes,
        "prices": prices,
        "day_pct_stock": pct,
        "vwap_bias_stock": vb,
        "cum_strength": cum,
        "stock_score": score,
        "stock_structure": score,
        "stock_timing": score,
        "stock_tier": tier,
        "stock_phase": phase,
        "stock_first": first,
        "open_low_stock": np.ones((3, n_stk), dtype=np.uint8),
        "sector_score": np.full((3, 1), 80.0, dtype=np.float32),
        "sector_tier": np.full((3, 1), 2, dtype=np.uint8),
        "sector_peers": np.full((3, 1), 8, dtype=np.int16),
        "sector_follow": np.ones((3, 1), dtype=bool),
        "day_pct": np.full((3, 1), 3.0, dtype=np.float32),
        "vwap_bias": np.full((3, 1), 1.0, dtype=np.float32),
        "sector_lead": np.zeros((3, 1), dtype=np.int32),
    }
    for s in (0, 1, 2):
        eng.update_tide_frame(frame, s, now=now + s * 60, allow_disk_hot_pool=False)

    assert ledger.get("600010") is not None
    assert ledger.get("600011") is not None


def test_sync_external_pillars_preserves_mainline_sector_and_limit_up_resonance_grade(tmp_path):
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "sec_keep.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    # 先由潮汐确立强主线：[行业]社会服务-旅游及酒店 (fs=70.9)，西域旅游 20cm 涨停
    eng.tide_day = today
    eng.tide_ts = now
    eng.tide_sectors = {
        "[行业]社会服务-旅游及酒店": {"sector": "[行业]社会服务-旅游及酒店", "follow_strength": 70.9, "vwap_bias": 1.2},
        "股权转让(并购重组)": {"sector": "股权转让(并购重组)", "follow_strength": 31.3, "vwap_bias": -0.3},
    }
    ledger.upsert_observation(
        code="300859",
        name="西域旅游",
        day=today,
        ts=now - 60,
        price=24.53,
        day_pct=20.01,
        sector="[行业]社会服务-旅游及酒店",
        sector_follow_strength=70.9,
        sources=["tide", "ladder"],
        gradient=3,
        gradient_label="G3 共振确认",
        strong_keep=True,
    )

    # 随后潮汐股滑出 Top15 导致 tide_stocks 中暂无 300859，而 hot_pool 传来低分概念“股权转让(并购重组)”
    eng.tide_stocks = {}
    eng.hot_pool_stocks = {
        "300859": {
            "code": "300859",
            "seat": "CORE_LEADER",
            "watch_score": 82.0,
            "price": 24.53,
            "pct": 20.01,
            "sector": "concept:股权转让(并购重组)",
            "open_low": False,
            "evicted": False,
            "ts": now,
        }
    }
    eng.hot_pool_ts = now
    eng.hot_pool_day = today

    eng.sync_external_pillars(now=now, day=today, allow_disk_hot_pool=False)
    it = ledger.get("300859")
    assert it is not None
    assert it.current_sector == "[行业]社会服务-旅游及酒店"
    assert it.sector_follow_strength >= 70.0
    assert it.gradient >= 3 and it.strong_keep is True


def test_ebb_muted_during_call_auction_and_debounced_on_high_level_shakeout(tmp_path):
    import datetime as dt
    import pandas as pd

    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "ebb_debounce.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    # 1. 09:27 集合竞价时间点：sync_external_pillars 与 minutes<575 均不得触发退潮预警
    call_dt = dt.datetime.now().replace(hour=9, minute=27, second=0, microsecond=0)
    call_ts = call_dt.timestamp()
    call_day = call_dt.strftime("%Y-%m-%d")
    ledger.upsert_observation(
        code="002467", name="二六三", day="2026-12-08", ts=call_ts - 86400,
        price=4.61, day_pct=10.0, sector="人工智能", sector_follow_strength=63.2,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    df_call = pd.DataFrame(
        [{"name": "二六三", "trade": 4.80, "changepercent": 4.1, "high": 5.05, "vwap": 5.36, "trade_date": call_day, "ts": call_ts}],
        index=["002467"],
    )
    res_call = eng.sync_external_pillars(now=call_ts, day=call_day, allow_disk_hot_pool=False, market_df=df_call)
    assert res_call["ebb_events"] == []
    assert ledger.get("002467").ebb_level == 0

    # 2. 盘中 +8.2% 高位单帧开板震荡 (dp>=7%) 不得单帧误发 EBB_BREAK_WARN，第二帧持续破位才确认
    noon_ts = call_dt.replace(hour=10, minute=10, second=0).timestamp()
    df_shake1 = pd.DataFrame(
        [{"name": "二六三", "trade": 4.99, "changepercent": 8.2, "high": 5.07, "vwap": 5.08, "trade_date": call_day, "ts": noon_ts}],
        index=["002467"],
    )
    # 模拟深破均线的单帧高位震荡
    res_s1 = eng.sync_external_pillars(now=noon_ts, day=call_day, allow_disk_hot_pool=False, market_df=df_shake1)
    assert res_s1["ebb_events"] == []

    # 翻绿或真实破均线 (dp < 3%) 必须立即触发退潮，无延迟
    df_real_drop = pd.DataFrame(
        [{"name": "二六三", "trade": 4.55, "changepercent": -1.3, "high": 5.07, "vwap": 4.85, "trade_date": call_day, "ts": noon_ts + 60}],
        index=["002467"],
    )
    res_drop = eng.sync_external_pillars(now=noon_ts + 60, day=call_day, allow_disk_hot_pool=False, market_df=df_real_drop)
    assert any(e["code"] == "002467" and e["kind"] in ("EBB_EARLY_WARN", "EBB_BREAK_WARN") for e in res_drop["ebb_events"])


def test_build_today_actionable_opportunities_classification_and_sorting(tmp_path):
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "opp.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    # 准备一只昨日留强股(000721 -> 今日回踩承接低吸) 与一只已退潮破位股(000999 -> 必须被剔除)
    ledger.upsert_observation(
        code="000721", name="西安饮食", day="2026-12-09", ts=now - 86400,
        price=7.50, day_pct=10.0, sector="旅游及酒店", sector_follow_strength=75.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    ledger.upsert_observation(
        code="000721", name="西安饮食", day=today, ts=now,
        price=7.65, day_pct=2.0, sector="旅游及酒店", sector_follow_strength=72.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    ledger.upsert_observation(
        code="000999", name="退潮破位股", day=today, ts=now,
        price=9.50, day_pct=-4.5, sector="弱势", sector_follow_strength=22.0,
        sources=["tide"], gradient=0, gradient_label="G0 走弱淘汰", strong_keep=False, broken=True,
    )
    ledger.get("000999").ebb_level = 2

    # 构造带5只代表股票的实时 frame:
    # 0: 西安饮食 (多日留强承接低吸, dp=2.0, tier=2)
    # 1: 黄金起爆股 002281 (dp=5.2, vb=1.1, fs=78, tier=1, open_low=1)
    # 2: 冲板窗口股 300308 (dp=19.0 -> headroom=0.7, vb=2.5, fs=78, tier=3)
    # 3: 已封涨停股 601579 (dp=10.0 -> headroom=0.0, is_sealed=True)
    # 4: 破位淘汰股 000999 (phase=4/tier=5 -> 必须排除)
    frame = {
        "day": today,
        "latest": 0,
        "minutes": np.array([615], dtype=np.int16),  # 10:15
        "codes": ("000721", "002281", "300308", "601579", "000999"),
        "names": ("西安饮食", "光迅科技", "中际旭创", "会稽山", "退潮破位股"),
        "sectors": ("旅游及酒店", "光通信"),
        "groups": (np.array([0, 3], dtype=np.int32), np.array([1, 2, 4], dtype=np.int32)),
        "stock_ids": np.array([0, 3, 1, 2, 4], dtype=np.int32),
        "sector_ids": np.array([0, 0, 1, 1, 1], dtype=np.int32),
        "prices": np.array([[7.65, 42.0, 119.0, 29.30, 9.50]], dtype=np.float32),
        "day_pct_stock": np.array([[2.0, 5.2, 19.0, 10.0, -4.5]], dtype=np.float32),
        "vwap_bias_stock": np.array([[0.3, 1.1, 2.5, 1.8, -3.0]], dtype=np.float32),
        "cum_strength": np.array([[1.2, 2.8, 3.6, 3.2, -2.5]], dtype=np.float32),
        "stock_score": np.array([[74.0, 84.0, 86.0, 88.0, 20.0]], dtype=np.float32),
        "stock_structure": np.array([[74.0, 84.0, 85.0, 88.0, 20.0]], dtype=np.float32),
        "stock_timing": np.array([[70.0, 82.0, 80.0, 84.0, 18.0]], dtype=np.float32),
        "stock_tier": np.array([[2, 1, 3, 4, 5]], dtype=np.uint8),
        "stock_phase": np.array([[2, 1, 2, 5, 4]], dtype=np.uint8),
        "stock_support": np.array([[7.52, 40.5, 114.0, 28.0, 9.0]], dtype=np.float32),
        "strength": np.array([[0.4, 0.9, 1.1, 0.5, -1.2]], dtype=np.float32),
        "stock_anomaly": np.array([[75.0, 88.0, 92.0, 90.0, 10.0]], dtype=np.float32),
        "stock_vol_ratio": np.array([[1.2, 1.5, 1.8, 0.7, 1.4]], dtype=np.float32),
        "stock_first": np.array([[0, 0, 0, 0, -1]], dtype=np.int16),
        "open_low_stock": np.array([[0, 1, 0, 1, 0]], dtype=np.uint8),
        "sector_score": np.array([[76.0, 78.0]], dtype=np.float32),
        "sector_tier": np.array([[2, 2]], dtype=np.uint8),
        "sector_peers": np.array([[7, 8]], dtype=np.int16),
        "sector_follow": np.array([[True, True]], dtype=bool),
        "day_pct": np.array([[2.5, 3.0]], dtype=np.float32),
        "vwap_bias": np.array([[0.8, 1.0]], dtype=np.float32),
        "sector_lead": np.array([[0, 1]], dtype=np.int32),
    }

    # 仅看可买机会：必须排除 601579(已封板) 和 000999(退潮破位)
    res_buy = eng.build_today_actionable_opportunities(frame=frame, slot=0, only_buyable=True)
    assert res_buy["clock"] == "10:15"
    assert res_buy["counts"]["sealed"] == 1
    assert res_buy["counts"]["buyable"] >= 3
    tags_by_code = {r["code"]: r["action_tag"] for r in res_buy["rows"]}
    assert "000999" not in tags_by_code
    assert "601579" not in tags_by_code
    assert tags_by_code["002281"] == "🔥黄金起爆"
    assert tags_by_code["000721"] == "🎯承接低吸"
    assert tags_by_code["300308"] == "⚡冲板窗口"
    # 黄金起爆优先级最高，排在首位
    assert res_buy["rows"][0]["code"] == "002281"

    # 包含已封涨停，但可买股必须排在已封板之前
    res_all = eng.build_today_actionable_opportunities(frame=frame, slot=0, only_buyable=False)
    all_codes = [r["code"] for r in res_all["rows"]]
    assert "601579" in all_codes and "000999" not in all_codes
    assert all_codes[-1] == "601579"

    # 无 frame 时退化基于内存 tide_stocks / ledger 工作
    eng.tide_day = today
    eng.tide_stocks = {
        "002281": {"code": "002281", "name": "光迅科技", "rank": 1, "sector": "光通信", "follow_strength": 78.0, "tier": 1, "phase": 1, "price": 42.0, "pct": 5.2, "vwap_bias": 1.1, "ts": now},
    }
    res_mem = eng.build_today_actionable_opportunities(frame=None, day=today, only_buyable=True)
    assert any(r["code"] == "002281" and r["buyable"] for r in res_mem["rows"])


def test_qt_stock_catch_dialog_today_opportunity_mode_and_buyable_toggle(tmp_path, monkeypatch):
    from ats.ui.market_tide_stock_catch import StockCatchDialog, StockCatchModel

    _get_app()
    assert len(StockCatchModel.HEADERS) == 19

    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "qt_opp.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    eng.tide_day = today
    eng.tide_stocks = {
        "002281": {"code": "002281", "name": "光迅科技", "rank": 1, "sector": "光通信", "follow_strength": 78.0, "tier": 1, "phase": 1, "price": 42.0, "pct": 5.2, "vwap_bias": 1.1, "ts": now},
        "601579": {"code": "601579", "name": "会稽山", "rank": 2, "sector": "酿酒", "follow_strength": 75.0, "tier": 4, "phase": 5, "price": 29.3, "pct": 10.0, "vwap_bias": 1.8, "ts": now},
    }
    ledger.upsert_observation(
        code="601579", name="会稽山", day=today, ts=now,
        price=29.3, day_pct=10.0, sector="酿酒", sector_follow_strength=75.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )

    monkeypatch.setattr(CatcherAlignmentEngine, "get_instance", classmethod(lambda cls: eng))
    cfg = str(tmp_path / "opp_cfg.json")
    dlg = StockCatchDialog(lambda _d, _t, _i: "承接确认", cfg, None)
    try:
        # 互斥切换：开启今日机会后，多日跟踪自动取消，且仅可买默认过滤封板股 601579
        dlg.multiday_button.setChecked(True)
        assert dlg.multiday_button.isChecked() is True
        dlg.opportunity_button.setChecked(True)
        assert dlg.opportunity_button.isChecked() is True
        assert dlg.multiday_button.isChecked() is False
        assert dlg.buyable_only_button.isChecked() is True
        assert dlg.model.rowCount() == 1
        assert dlg.model.data(dlg.model.index(0, 0)) == "002281"
        assert "黄金起爆" in str(dlg.model.data(dlg.model.index(0, 11)))
        assert "今日可操作机会" in dlg.status.text()

        # 取消“仅可买”后展示包含已封涨停股 601579
        dlg.buyable_only_button.setChecked(False)
        assert dlg.model.rowCount() == 2
        codes = [dlg.model.data(dlg.model.index(i, 0)) for i in range(dlg.model.rowCount())]
        assert codes == ["002281", "601579"]

        # 搜名称过滤
        dlg.search.setText("会稽")
        assert dlg.model.rowCount() == 1
        assert dlg.model.data(dlg.model.index(0, 0)) == "601579"
        dlg.search.setText("")

        # 配置持久化恢复
        dlg.save(visible=True)
    finally:
        dlg.close()

    dlg2 = StockCatchDialog(lambda _d, _t, _i: "承接确认", cfg, None)
    try:
        assert dlg2.opportunity_button.isChecked() is True
        assert dlg2.buyable_only_button.isChecked() is False
        assert dlg2.multiday_button.isChecked() is False
    finally:
        dlg2.close()


def test_market_tide_dialog_today_opportunity_click_keys_context_menu_and_mode_switch(tmp_path, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QMenu
    from ats.ui.market_tide_dialog import MarketTideDialog

    _get_app()
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "e2e_opp.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    # 2个有效机会股：002281(光通信) 与 000721(旅游及酒店)（000721 在 slot 0 正常，在 slot 1 模拟尾盘退潮以验证严格因果）
    ledger.upsert_observation(
        code="002281", name="光迅科技", day=today, ts=now,
        price=42.0, day_pct=5.2, sector="光通信", sector_follow_strength=80.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    ledger.upsert_observation(
        code="000721", name="西安饮食", day="2026-12-09", ts=now - 86400,
        price=7.5, day_pct=10.0, sector="旅游及酒店", sector_follow_strength=75.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    ledger.upsert_observation(
        code="000721", name="西安饮食", day=today, ts=now,
        price=7.65, day_pct=2.0, sector="旅游及酒店", sector_follow_strength=74.0,
        sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
    )
    # 模拟 000721 在收盘(latest=1)已退潮，但 slot=0(早盘)尚未退潮
    ledger.get("000721").ebb_level = 2

    frame = {
        "day": today,
        "start": now - 36000,
        "latest": 1,
        "live": False,
        "last_quote": 36000,
        "last_live_quote": -1,
        "roster": "测试名册",
        "minutes": np.array([585, 900], dtype=np.int16),  # 09:45, 15:00
        "codes": ("002281", "000721"),
        "names": ("光迅科技", "西安饮食"),
        "sectors": ("光通信", "旅游及酒店"),
        "groups": (np.array([0], dtype=np.int32), np.array([1], dtype=np.int32)),
        "stock_ids": np.array([0, 1], dtype=np.int32),
        "sector_ids": np.array([0, 1], dtype=np.int32),
        "market_valid": np.array([2, 2], dtype=np.int32),
        "prices": np.array([[41.5, 7.65], [42.0, 7.10]], dtype=np.float32),
        "day_pct_stock": np.array([[4.0, 2.0], [5.2, -5.3]], dtype=np.float32),
        "vwap_bias_stock": np.array([[1.0, 0.3], [1.1, -3.2]], dtype=np.float32),
        "cum_strength": np.array([[2.2, 1.2], [2.8, -2.5]], dtype=np.float32),
        "stock_score": np.array([[84.0, 76.0], [86.0, 22.0]], dtype=np.float32),
        "stock_structure": np.array([[84.0, 76.0], [86.0, 22.0]], dtype=np.float32),
        "stock_timing": np.array([[82.0, 72.0], [84.0, 20.0]], dtype=np.float32),
        "stock_tier": np.array([[1, 2], [1, 5]], dtype=np.uint8),
        "stock_phase": np.array([[1, 2], [1, 4]], dtype=np.uint8),
        "stock_support": np.array([[40.2, 7.52], [40.5, 7.20]], dtype=np.float32),
        "strength": np.array([[0.8, 0.4], [0.9, -1.0]], dtype=np.float32),
        "stock_anomaly": np.array([[85.0, 75.0], [88.0, 15.0]], dtype=np.float32),
        "stock_vol_ratio": np.array([[1.4, 1.1], [1.5, 1.3]], dtype=np.float32),
        "stock_first": np.array([[0, 0], [0, 0]], dtype=np.int16),
        "open_low_stock": np.array([[1, 0], [1, 0]], dtype=np.uint8),
        "sector_score": np.array([[78.0, 76.0], [80.0, 30.0]], dtype=np.float32),
        "sector_tier": np.array([[2, 2], [2, 5]], dtype=np.uint8),
        "sector_peers": np.array([[7, 6], [8, 2]], dtype=np.int16),
        "sector_follow": np.array([[True, True], [True, False]], dtype=bool),
        "day_pct": np.array([[2.5, 1.8], [3.0, -2.1]], dtype=np.float32),
        "vwap_bias": np.array([[0.9, 0.5], [1.0, -1.2]], dtype=np.float32),
        "sector_lead": np.array([[0, 1], [0, 1]], dtype=np.int32),
    }

    # 6. 时间轴严格因果：在 slot=0 (09:45 < latest) 时，000721 不受收盘退潮(ebb_level=2)污染；在 slot=1 时被排除
    opp_early = eng.build_today_actionable_opportunities(frame=frame, slot=0, only_buyable=True)
    assert [r["code"] for r in opp_early["rows"]] == ["002281", "000721"]
    opp_late = eng.build_today_actionable_opportunities(frame=frame, slot=1, only_buyable=True)
    assert [r["code"] for r in opp_late["rows"]] == ["002281"]

    class _DummySource:
        root = None
        path = None
        include_industry = True
        enable_tdx = False
        memory_cache_provider = None
        def available_days(self):
            return (today,)
        def refresh(self, day="", frame=None, force_snapshot=False):
            return (today,), globals_frame
        def release_memory(self):
            pass

    globals_frame = frame
    monkeypatch.setattr(CatcherAlignmentEngine, "get_instance", classmethod(lambda cls: eng))
    links = []
    dialog = MarketTideDialog(
        source=_DummySource(),
        config_storage_path=str(tmp_path / "mt_opp.json"),
        link_stock_cb=lambda c, n: links.append((c, n)),
    )

    def wait_for(cond):
        deadline = time.monotonic() + 5.0
        while not cond() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert cond()

    dialog.show()
    try:
        wait_for(lambda: dialog.frame is frame)
        dialog.follow.setChecked(False)
        dialog.slider.setValue(0)  # 停在 09:45 槽位，2 只机会股均可见
        dialog.stock_catch_btn.click()
        win = dialog._stock_catch_window
        wait_for(lambda: win.model.data_frame is frame)

        # 切入 🎯 今日机会
        win.opportunity_button.setChecked(True)
        assert win.model.opportunity_rows is not None
        assert [win.model.data(win.model.index(i, 0)) for i in range(win.model.rowCount())] == ["002281", "000721"]

        # 1. 左键单击第 0 行 (002281) -> 主图预览、定位、异动联动与主表选中同步
        pt0 = win.view.visualRect(win.model.index(0, 0)).center()
        QTest.mouseClick(win.view.viewport(), Qt.MouseButton.LeftButton, pos=pt0)
        assert dialog._preview_stock_code == "002281"
        assert dialog._located_stock_code == "002281"
        assert links[-1][0] == "002281"

        # 2. 键盘上下联动 (Key_Down -> 000721, Key_Up -> 002281)，不丢失模型或重置焦点
        win.view.setFocus()
        win.view.setCurrentIndex(win.model.index(0, 0))
        QTest.keyClick(win.view, Qt.Key.Key_Down)
        assert dialog._preview_stock_code == "000721"
        assert links[-1][0] == "000721"
        QTest.keyClick(win.view, Qt.Key.Key_Up)
        assert dialog._preview_stock_code == "002281"
        assert links[-1][0] == "002281"

        # 3. 双击叠加 3D 走势
        pt1 = win.view.visualRect(win.model.index(1, 0)).center()
        QTest.mouseClick(win.view.viewport(), Qt.MouseButton.LeftButton, pos=pt1)
        QTest.mouseDClick(win.view.viewport(), Qt.MouseButton.LeftButton, pos=pt1)
        assert "000721" in dialog._overlay_stock_codes

        # 4. 右键菜单验证（潮汐重点关注、叠加、潮汐定位板块、轨迹详情等），并在 frame=None 时无崩溃
        seen_actions = []
        def pick_menu_action(target_substr):
            def _exec(menu, *_a):
                nonlocal seen_actions
                seen_actions = [a.text() for a in menu.actions() if a.text()]
                act = next(a for a in menu.actions() if target_substr in a.text())
                act.trigger()
                return act
            return _exec

        monkeypatch.setattr(QMenu, "exec", pick_menu_action("潮汐定位"))
        win.view.customContextMenuRequested.emit(pt1)
        assert any("设为潮汐重点关注" in t for t in seen_actions)
        assert any("3D 走势" in t for t in seen_actions)
        assert any("多日轨迹与盈利曲线" in t for t in seen_actions)
        assert any("潮汐定位【旅游及酒店】板块" in t for t in seen_actions)
        assert dialog.sector.currentText().startswith("旅游及酒店")
        assert dialog._selected_stock_code == "000721"
        QTest.qWait(30)  # 延后重绘落地后，模型不得被重置丢焦
        assert win.model.opportunity_rows is not None
        win.view.setFocus()
        win.view.setCurrentIndex(win.model.index(1, 0))
        QTest.keyClick(win.view, Qt.Key.Key_Up)
        assert dialog._preview_stock_code == "002281"
        assert win.view.currentIndex().row() == 0

        # 6b. 数据版本未推进时不空转重建：定时器 tick 不得触发重新计算
        calls = []
        orig_build = eng.build_today_actionable_opportunities
        monkeypatch.setattr(eng, "build_today_actionable_opportunities", lambda **kw: calls.append(1) or orig_build(**kw))
        win._on_opp_timer_tick()
        win._on_opp_timer_tick()
        assert calls == []
        eng._data_rev += 1
        win._on_opp_timer_tick()
        assert len(calls) == 1
        win._on_opp_timer_tick()
        assert len(calls) == 1
        monkeypatch.setattr(eng, "build_today_actionable_opportunities", orig_build)
        monkeypatch.setattr(QMenu, "exec", pick_menu_action("设为潮汐重点关注"))
        win.view.customContextMenuRequested.emit(pt0)
        assert "002281" in dialog._tide_favorite_codes

        # frame=None 下右键安全降级不崩溃
        saved_frame = dialog.frame
        dialog.frame = None
        try:
            monkeypatch.setattr(QMenu, "exec", pick_menu_action("复制股票代码"))
            win.view.customContextMenuRequested.emit(pt0)
        finally:
            dialog.frame = saved_frame

        # 5. 模式互斥与回切闭环：勾选仅看退潮自动退出今日机会；取消后即时恢复 Top 10（不再卡死）
        win.ebb_only_button.setChecked(True)
        assert win.opportunity_button.isChecked() is False
        win.ebb_only_button.setChecked(False)
        assert win.model.opportunity_rows is None
        assert win.model.multiday_rows is None
        assert win.model.data_frame is frame
        assert "Top 10" in win.status.text()
    finally:
        dialog.close()


def test_limit_pct_distinguishes_st_and_seal_thresholds_consistent():
    from ats.fusion import catcher_alignment as ca

    assert ca._limit_pct_for_code("600000", "ST某某") == 4.6
    assert ca._seal_pct_for_code("600000", "*ST某某") == 4.8
    assert ca._limit_pct_for_code("600000", "浦发银行") == 9.3
    assert ca._seal_pct_for_code("600000", "浦发银行") == 9.7
    assert ca._limit_pct_for_code("300001", "ST创业") == 19.2  # 创业板 ST 仍按 20%
    assert ca._seal_pct_for_code("688001", "x") == 19.7
    assert ca._limit_pct_for_code("830001", "x") == 29.0
    assert ca._seal_pct_for_code("830001", "x") == 29.5
    assert ca._is_limit_up_like("600000", 4.8, 0.2, "ST某某") is True
    assert ca._is_limit_up_like("600000", 4.8, 0.2, "浦发银行") is False


def test_ebb_debounce_counts_distinct_slots_not_repeated_calls(tmp_path):
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "d.json"), persist_enabled=False)
    eng = CatcherAlignmentEngine(ledger=ledger)
    # 同一槽位重复喂入 5 次：不得被当作 2 帧确认
    for _ in range(5):
        lvl, _lbl, _r = eng._debounce_high_level_ebb("2026-12-10", "600000", 2, "x", "r", 5.0, 0.5, tick_key=("s", 100))
    assert lvl == 1
    # 下一槽位仍处于退潮 -> 第 2 帧确认放行 2 级
    lvl, _lbl, _r = eng._debounce_high_level_ebb("2026-12-10", "600000", 2, "x", "r", 5.0, 0.5, tick_key=("s", 101))
    assert lvl == 2
    # dp>=7 首帧 2 级降为 1 级而非完全屏蔽
    lvl, *_ = eng._debounce_high_level_ebb("2026-12-10", "600001", 2, "x", "r", 8.0, 0.5, tick_key=("s", 1))
    assert lvl == 1
    # 跨日清理
    eng._purge_stale_ebb_streaks("2026-12-11")
    assert not eng._ebb_high_streaks and not eng._ebb_high_streak_meta


def test_catcher_alignment_v3_water_compact_theme_race_and_replay_causality(tmp_path):
    """B2 门禁：紧凑题材归因、水量摘要、赛马排名、三段式预埋价位与历史槽位回放零未来泄露。"""
    import numpy as np
    from ats.fusion.daily_position_matrix import DailyPositionMatrix

    today = time.strftime("%Y-%m-%d", time.localtime(time.time()))
    n_stk = 250
    n_slots = 40
    codes = tuple(f"{i:06d}" for i in range(n_stk))
    names = tuple("华宏测试" if i == 0 else f"股{i}" for i in range(n_stk))
    # 宽基 220 股 "新能源汽车" vs 紧凑 30 股 "稀土永磁"
    grp_broad = np.arange(220, dtype=np.int32)
    grp_compact = np.arange(30, dtype=np.int32)
    stock_ids = np.concatenate([grp_broad, grp_compact])
    sector_ids = np.concatenate([
        np.zeros(len(grp_broad), dtype=np.int32),
        np.ones(len(grp_compact), dtype=np.int32),
    ])

    prices = np.full((n_slots, n_stk), 10.0, dtype=np.float32)
    day_pct = np.full((n_slots, n_stk), -1.2, dtype=np.float32)
    vb_stk = np.full((n_slots, n_stk), -0.5, dtype=np.float32)
    vols = np.full((n_slots, n_stk), 1000.0, dtype=np.float32)
    tiers = np.full((n_slots, n_stk), 3, dtype=np.uint8)
    phases = np.ones((n_slots, n_stk), dtype=np.uint8)
    anom = np.full((n_slots, n_stk), 30.0, dtype=np.float32)

    # 紧凑板块 0..7 号股逆势走强 + 吸水量放大
    for s in range(n_slots):
        prices[s, :8] = 10.0 + 0.02 * s
        day_pct[s, :8] = 2.5 + 0.05 * s
        vb_stk[s, :8] = 1.2 + 0.02 * s
        vols[s, :8] = 3500.0
        tiers[s, :8] = 1
        anom[s, :8] = 75.0
    # 宽基独有后半股弱势
    day_pct[:, 30:] = -1.8
    vb_stk[:, 30:] = -0.8

    sec_score = np.zeros((n_slots, 2), dtype=np.float32)
    sec_score[:, 0] = 48.0
    sec_score[:, 1] = 82.0
    sec_vb = np.zeros((n_slots, 2), dtype=np.float32)
    sec_vb[:, 0] = -0.3
    sec_vb[:, 1] = 1.5
    sec_tier = np.zeros((n_slots, 2), dtype=np.uint8)
    sec_tier[:, 0] = 3
    sec_tier[:, 1] = 2
    sec_peers = np.zeros((n_slots, 2), dtype=np.int32)
    sec_peers[:, 0] = 8
    sec_peers[:, 1] = 8
    sec_follow = np.zeros((n_slots, 2), dtype=bool)
    sec_follow[:, 1] = True

    frame = {
        "day": today,
        "codes": codes,
        "names": names,
        "sectors": ("新能源汽车", "稀土永磁"),
        "groups": (grp_broad, grp_compact),
        "stock_ids": stock_ids,
        "sector_ids": sector_ids,
        "latest": n_slots - 1,
        "minutes": np.arange(570, 570 + n_slots, dtype=np.int32),
        "prices": prices,
        "day_pct_stock": day_pct,
        "vwap_bias_stock": vb_stk,
        "volumes": vols,
        "amounts": vols * prices,
        "stock_tier": tiers,
        "stock_phase": phases,
        "stock_anomaly": anom,
        "stock_score": anom,
        "stock_support": prices * 0.99,
        "sector_score": sec_score,
        "sector_tier": sec_tier,
        "sector_peers": sec_peers,
        "sector_follow": sec_follow,
        "vwap_bias": sec_vb,
        "market_up_ratio": np.full(n_slots, 22.0, dtype=np.float32),
        "market_avg_pct": np.full(n_slots, -1.3, dtype=np.float32),
        "market_water_vr": np.full(n_slots, 1.15, dtype=np.float32),
        "market_water_norm_vr": np.full(n_slots, 1.18, dtype=np.float32),
        "market_water_accel": np.full(n_slots, 0.12, dtype=np.float32),
        "market_wave_phase": np.full(n_slots, 2, dtype=np.uint8),
        "market_cum_vol": np.linspace(1e6, 2e7, n_slots, dtype=np.float64),
    }

    z_f = np.zeros(n_stk, dtype=np.float32)
    z_b = np.zeros(n_stk, dtype=bool)
    z_u = np.zeros(n_stk, dtype=np.uint8)
    z_64 = np.zeros(n_stk, dtype=np.float64)
    rc_ok = z_b.copy(); rc_ok[0] = True
    yw_ok = z_b.copy(); yw_ok[0] = True
    trig = z_f.copy(); trig[0] = 12.43
    stp = z_f.copy(); stp[0] = 11.73
    tp1 = z_f.copy(); tp1[0] = 12.99
    imp = z_f.copy(); imp[0] = 32.2
    plat = z_f.copy(); plat[0] = 2.8
    vs = z_f.copy(); vs[0] = 0.34
    dpm = DailyPositionMatrix(
        asof_date=today,
        source_last_date="2026-12-24",
        codes=codes,
        valid_mask=np.ones(n_stk, dtype=bool),
        ma5_prev=z_f, ma10_prev=z_f, ma20_prev=z_f,
        ma_spread_pct=z_f, ma20_slope_5d_pct=z_f, bias20_prev_pct=z_f,
        prev_close=np.full(n_stk, 10.0, dtype=np.float32),
        prev_high=z_f, prev_low=z_f, prev_high_5d=z_f, prev_low_5d=z_f,
        avg_vol_5d=np.full(n_stk, 50000.0, dtype=np.float32),
        td_buy=z_u, td_sell=z_u,
        hist_pv_2=z_64, hist_vol_2=z_64, hist_pv_4=z_64, hist_vol_4=z_64,
        hist_pv_19=z_64, hist_vol_19=z_64,
        entry_gate_ok=np.ones(n_stk, dtype=bool),
        is_low_reversal=z_b,
        imp_amp_pct=imp, plat_amp_pct=plat, vol_shrink_ratio=vs,
        red_circle_ok=rc_ok, yellow_wake_flag=yw_ok,
        trigger_break_px=trig, stop_px=stp, tp1_px=tp1,
    )

    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "v3_eng.json"), persist_enabled=False)
    eng = CatcherAlignmentEngine(ledger=ledger)
    eng.set_daily_position_matrix(today, dpm)
    eng.update_tide_frame(frame, slot=n_slots - 1)

    v3_sum = eng.get_v3_market_summary()
    assert v3_sum["mkt_water_norm_vr"] == pytest.approx(1.18, abs=0.01)
    assert v3_sum["wave_short"] == "放水退潮"
    assert v3_sum["pool_size"] == 1

    opp = eng.build_today_actionable_opportunities(frame=frame, slot=n_slots - 1, only_buyable=False)
    row0 = next((r for r in opp["rows"] if r["code"] == "000000"), None)
    assert row0 is not None
    assert row0["compact_sector"] == "稀土永磁"
    assert row0["rank_dp_pct"] >= 90.0
    assert row0["rank_vb_pct"] >= 90.0
    assert row0["base_stage"] == "YELLOW_WAKE"
    assert row0["trigger_break_px"] == pytest.approx(12.43, abs=0.01)
    assert row0["stop_px"] == pytest.approx(11.73, abs=0.01)
    assert row0["tp1_px"] == pytest.approx(12.99, abs=0.01)

    # 历史槽位回放：不得泄露最新槽位（live_slot=39）的动能/生态接替状态
    opp_early = eng.build_today_actionable_opportunities(frame=frame, slot=10, only_buyable=False)
    row0_e = next((r for r in opp_early["rows"] if r["code"] == "000000"), None)
    assert row0_e is not None
    assert row0_e["compact_sector"] == "稀土永磁"
    assert row0_e["kinetic_stage"] == 0
    assert row0_e["kinetic_label"] == ""
    assert opp_early["v3_summary"]["handoff_events"] == []


def test_market_tide_v3_ui_water_badge_and_follow_transfer(tmp_path):
    """B3/B4 门禁：19列契约、紧凑题材/预埋价位展示与一键转入跟单管理器（0股观察 / 100股T+1试仓）。"""
    from PyQt6.QtCore import Qt
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from ats.execution_follow.contracts import PHASE_T0_LOCKED, PHASE_WATCHING
    from ats.execution_follow.position_manager import FollowPositionManager
    from ats.ui.market_tide_stock_catch import (
        StockCatchModel,
        transfer_stock_to_follow_manager,
    )

    _app = QApplication.instance() or QApplication([])
    assert len(StockCatchModel.HEADERS) == 19
    model = StockCatchModel(lambda _d, _t, _sid: "")
    opp_row = {
        "code": "002645",
        "name": "华宏科技",
        "catch_time": "09:40",
        "price": 12.48,
        "day_pct": 2.13,
        "vwap_bias": 0.65,
        "headroom_pct": 7.87,
        "support_price": 12.10,
        "momentum_5m": 0.8,
        "anomaly": 82.0,
        "vol_ratio": 2.4,
        "action_tag": "🔥黄金起爆",
        "buyable": True,
        "action_hint": "起爆可关注",
        "action_reason": "主线强",
        "gradient": 3,
        "gradient_label": "G3 共振确认",
        "sector": "新能源汽车",
        "sector_follow_strength": 60.0,
        "compact_sector": "稀土永磁",
        "compact_fs": 65.0,
        "top3_compact_themes": ["稀土永磁(65)", "新能源汽车(40)"],
        "rank_dp_pct": 95.0,
        "rank_vb_pct": 92.0,
        "delta_rank_vb_30m": 40.0,
        "water_conc": 4.51,
        "kinetic_label": "⚡引领冲关",
        "base_stage": "YELLOW_WAKE",
        "trigger_break_px": 12.43,
        "stop_px": 11.73,
        "tp1_px": 12.99,
        "near_miss_hint": "",
    }
    model.set_opportunity_rows([opp_row])
    assert model.columnCount() == 19
    assert "稀土永磁(65)" in str(model.data(model.index(0, 13), Qt.ItemDataRole.DisplayRole))
    col18 = str(model.data(model.index(0, 18), Qt.ItemDataRole.DisplayRole))
    assert "⚡引领冲关" in col18 and "12.43" in col18 and "11.73" in col18
    tip = str(model.data(model.index(0, 1), Qt.ItemDataRole.ToolTipRole))
    assert "稀土永磁" in tip and "YELLOW_WAKE" in tip and "12.99" in tip and "4.51x" in tip

    # 隔离测试跟单管理器（不触碰真实 FollowPositionManager 状态文件）
    tmp_mgr = FollowPositionManager(
        state_path=tmp_path / "follow_state.json",
        audit_log_path=tmp_path / "follow_audit.jsonl",
    )
    pos0 = transfer_stock_to_follow_manager(
        "002645", "华宏科技",
        shares=0,
        row_rec=opp_row,
        pos_manager=tmp_mgr,
        today_str="2026-12-25",
    )
    assert pos0.phase == PHASE_WATCHING
    assert pos0.current_shares == 0
    assert "触发12.43" in pos0.notes and "止损11.73" in pos0.notes and "目标12.99" in pos0.notes
    assert "稀土永磁" in pos0.notes

    pos100 = transfer_stock_to_follow_manager(
        "002645", "华宏科技",
        shares=100,
        row_rec=opp_row,
        pos_manager=tmp_mgr,
        today_str="2026-12-25",
    )
    assert pos100.phase == PHASE_T0_LOCKED
    assert pos100.current_shares == 100
    assert pos100.sellable_shares == 0
    assert pos100.is_observer_lot is True
    assert "触发12.43" in pos100.notes


def test_catcher_alignment_replay_v3_and_linkage_badge(tmp_path):
    """M1 门禁：盘后/历史回放态同样执行 V3 水量/赛马/紧凑题材，不发实盘广播；get_v3_linkage_badge 与 build_v3_pendulum_view 正常输出。"""
    import numpy as np
    from ats.fusion.daily_position_matrix import DailyPositionMatrix

    past_day = "2026-12-25"
    n_stk = 60
    n_slots = 20
    codes = tuple(f"{i:06d}" for i in range(n_stk))
    names = tuple("联域测试" if i == 0 else f"股{i}" for i in range(n_stk))
    grp_a = np.arange(15, dtype=np.int32)
    grp_b = np.arange(n_stk, dtype=np.int32)
    stock_ids = np.concatenate([grp_a, grp_b])
    sector_ids = np.concatenate([np.zeros(len(grp_a), dtype=np.int32), np.ones(len(grp_b), dtype=np.int32)])
    prices = np.full((n_slots, n_stk), 10.0, dtype=np.float32)
    dp = np.full((n_slots, n_stk), -1.5, dtype=np.float32)
    vb = np.full((n_slots, n_stk), -0.4, dtype=np.float32)
    vols = np.full((n_slots, n_stk), 1000.0, dtype=np.float32)
    obv_s = np.zeros((n_slots, n_stk), dtype=np.uint8)
    cp_s = np.full((n_slots, n_stk), 0.3, dtype=np.float32)
    for s in range(n_slots):
        prices[s, :5] = 10.0 + 0.03 * s
        dp[s, :5] = 3.0 + 0.1 * s
        vb[s, :5] = 1.5
        vols[s, :5] = 5000.0
        obv_s[s, :5] = 1
        cp_s[s, :5] = 0.9

    frame = {
        "day": past_day,
        "codes": codes,
        "names": names,
        "sectors": ("稀土永磁", "全部概念"),
        "groups": (grp_a, grp_b),
        "stock_ids": stock_ids,
        "sector_ids": sector_ids,
        "latest": n_slots - 1,
        "minutes": np.arange(570, 570 + n_slots, dtype=np.int32),
        "prices": prices,
        "day_pct_stock": dp,
        "vwap_bias_stock": vb,
        "volumes": vols,
        "amounts": vols * prices,
        "stock_obv_strong": obv_s,
        "stock_close_pos": cp_s,
        "stock_tier": np.full((n_slots, n_stk), 2, dtype=np.uint8),
        "stock_phase": np.ones((n_slots, n_stk), dtype=np.uint8),
        "stock_anomaly": np.full((n_slots, n_stk), 70.0, dtype=np.float32),
        "stock_score": np.full((n_slots, n_stk), 70.0, dtype=np.float32),
        "sector_score": np.tile(np.array([80.0, 40.0], dtype=np.float32), (n_slots, 1)),
        "vwap_bias": np.tile(np.array([1.2, -0.5], dtype=np.float32), (n_slots, 1)),
        "market_up_ratio": np.full(n_slots, 18.0, dtype=np.float32),
        "market_avg_pct": np.full(n_slots, -1.6, dtype=np.float32),
        "market_water_vr": np.full(n_slots, 1.08, dtype=np.float32),
        "market_water_norm_vr": np.full(n_slots, 1.12, dtype=np.float32),
        "market_water_accel": np.full(n_slots, 0.05, dtype=np.float32),
        "market_wave_phase": np.full(n_slots, 2, dtype=np.uint8),
        "market_cum_vol": np.linspace(1e6, 5e6, n_slots, dtype=np.float64),
    }

    z_f = np.zeros(n_stk, dtype=np.float32)
    z_b = np.zeros(n_stk, dtype=bool)
    z_u = np.zeros(n_stk, dtype=np.uint8)
    z_64 = np.zeros(n_stk, dtype=np.float64)
    rc = z_b.copy(); rc[0] = True
    yw = z_b.copy(); yw[0] = True
    trig = z_f.copy(); trig[0] = 10.6
    stp = z_f.copy(); stp[0] = 9.9
    tp1 = z_f.copy(); tp1[0] = 11.2
    dpm = DailyPositionMatrix(
        asof_date=past_day, source_last_date="2026-12-24", codes=codes,
        valid_mask=np.ones(n_stk, dtype=bool),
        ma5_prev=z_f, ma10_prev=z_f, ma20_prev=z_f,
        ma_spread_pct=z_f, ma20_slope_5d_pct=z_f, bias20_prev_pct=z_f,
        prev_close=np.full(n_stk, 10.0, dtype=np.float32),
        prev_high=z_f, prev_low=z_f, prev_high_5d=z_f, prev_low_5d=z_f,
        avg_vol_5d=np.full(n_stk, 50000.0, dtype=np.float32),
        td_buy=z_u, td_sell=z_u,
        hist_pv_2=z_64, hist_vol_2=z_64, hist_pv_4=z_64, hist_vol_4=z_64,
        hist_pv_19=z_64, hist_vol_19=z_64,
        entry_gate_ok=np.ones(n_stk, dtype=bool), is_low_reversal=z_b,
        red_circle_ok=rc, yellow_wake_flag=yw,
        trigger_break_px=trig, stop_px=stp, tp1_px=tp1,
    )

    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "m1.json"), persist_enabled=False)
    eng = CatcherAlignmentEngine(ledger=ledger)
    eng.set_daily_position_matrix(past_day, dpm)
    res = eng.update_tide_frame(frame, slot=n_slots - 1, is_replay=True)
    # 回放态不得发送实盘播报事件，但 V3 状态与水量摘要必须已刷新
    assert res["v3_kinetic_events"] == []
    assert res["ecology_handoff_events"] == []
    v3_sum = eng.get_v3_market_summary()
    assert v3_sum["mkt_water_norm_vr"] == pytest.approx(1.12, abs=0.01)
    assert v3_sum["wave_short"] == "放水退潮"

    badge = eng.get_v3_linkage_badge("000000", day=past_day)
    assert badge["compact_sector"] == "稀土永磁"
    assert "突10.60/止9.90" in badge["detail_line"]

    view = eng.build_v3_pendulum_view(frame=frame, slot=10, limit=15)
    assert view["day"] == past_day
    assert len(view["rows"]) > 0
    assert view["rows"][0]["code"] == "000000"
    assert view["rows"][0]["compact_sector"] == "稀土永磁"
    assert view["rows"][0]["trigger_break_px"] == pytest.approx(10.6, abs=0.01)


def test_catcher_broadcaster_and_alert_notifier_v3_ecology_and_kinetic_routing(tmp_path):
    """M2 门禁：生态接替与 K1/K2/K4 动能信号正确走纯中文播报、冷却去重与 AlertNotifier 潮汐路由。"""
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster

    dispatched = []

    class _FakeNotifier:
        _notify_queue = ()

        def notify_special_signal(self, **kwargs):
            dispatched.append(dict(kwargs))
            return {"accepted": True, "source": kwargs.get("source"), "code": kwargs.get("code")}

    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "m2.json"), persist_enabled=False)
    eng = CatcherAlignmentEngine(ledger=ledger)
    bc = CatcherBroadcaster(notifier_provider=lambda: _FakeNotifier(), bypass_session_check=True)
    now_ts = time.time()

    handoff_evts = [{
        "type": "ECOLOGY_HANDOFF",
        "day": "2026-12-25",
        "new_sector": "稀土永磁",
        "ebbing_sectors": ["光通信"],
        "new_compact_fs": 65.0,
        "water_conc": 2.4,
        "lead_code": "002645",
    }]
    kin_evts = [{
        "kind": "V3_K2_CHARGE",
        "code": "002645",
        "name": "华宏科技",
        "compact_sector": "稀土永磁",
        "compact_fs": 65.0,
        "rank_dp_pct": 98.0,
        "rank_vb_pct": 96.0,
        "water_conc": 4.5,
        "trigger_break_px": 12.43,
        "stop_px": 11.73,
        "vwap_bias": 1.2,
    }]

    sent1 = bc.process_updates(
        [], [], eng,
        ecology_handoff_events=handoff_evts,
        v3_kinetic_events=kin_evts,
        now=now_ts,
    )
    assert len(sent1) == 2
    sources = {r["source"] for r in dispatched}
    assert sources == {"潮汐生态接替", "潮汐钟摆V3"}
    assert any("新生态接替" in r["reason"] and "稀土永磁" in r["reason"] for r in dispatched)
    assert any("钟摆引领冲关" in r["reason"] and "12.43" in r["reason"] for r in dispatched)

    # 冷却期内重复帧必须抑制，避免刷屏
    sent2 = bc.process_updates(
        [], [], eng,
        ecology_handoff_events=handoff_evts,
        v3_kinetic_events=kin_evts,
        now=now_ts + 5.0,
    )
    assert sent2 == []


def test_hot_pool_presenter_v3_linkage_badge_and_detail(tmp_path, monkeypatch):
    """M3 门禁：梯度热榜 linkage_snapshot / linkage_cell 透出 V3 水量摘要、紧凑题材、动能徽标与预埋价位。"""
    import ats.ui.hot_pool_presenter as hp_mod

    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "m3_hp.json"), persist_enabled=False)
    eng = CatcherAlignmentEngine(ledger=ledger)
    eng.tide_day = today
    eng.tide_ts = now
    eng.tide_stocks = {
        "002645": {"rank": 1, "sector": "新能源汽车", "follow_strength": 68.0},
    }
    eng._v3_day = today
    eng._v3_water_snap = {
        "wave_phase": "PANIC_EBB",
        "wave_label": "🔻放水退潮",
        "wave_short": "放水退潮",
        "mkt_water_norm_vr": 1.15,
    }
    eng._v3_stock_cache["002645"] = {
        "compact_sector": "稀土永磁",
        "compact_fs": 65.0,
        "rank_dp_pct": 98.0,
        "rank_vb_pct": 96.0,
        "water_conc": 4.51,
        "kinetic_label": "⚡引领冲关",
    }
    monkeypatch.setattr(CatcherAlignmentEngine, "get_instance", classmethod(lambda cls: eng))
    monkeypatch.setattr(hp_mod, "_tdx_quote_session_active", lambda: True)
    snap = hp_mod.ats_linkage_snapshot(now, today)
    assert snap["tide"]["v3_summary"]["wave_short"] == "放水退潮"
    val, detail = hp_mod.linkage_cell(snap, "tide", "002645")
    assert "Top1·稀土永磁(68)" in val
    assert val.endswith("·⚡冲关")
    assert "稀土永磁(65)" in detail and "4.51x" in detail


def test_stock_catch_replay_v3_stats_and_pendulum_mode(tmp_path):
    """M4 门禁：盘后回放帧下个股捕手统计栏显示💧水量/波次，🐎V3钟摆视图严格按当前槽位输出19列，切回Top10正常。"""
    import numpy as np
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    _app = QApplication.instance() or QApplication([])
    past_day = "2026-12-25"
    n_stk, n_slots = 40, 15
    codes = tuple(f"{i:06d}" for i in range(n_stk))
    names = tuple("联域测试" if i == 0 else f"股{i}" for i in range(n_stk))
    grp0 = np.arange(15, dtype=np.int32)
    grp1 = np.arange(n_stk, dtype=np.int32)
    frame = {
        "day": past_day,
        "version": 1,
        "codes": codes,
        "names": names,
        "sectors": ("稀土永磁", "全部概念"),
        "groups": (grp0, grp1),
        "stock_ids": np.concatenate([grp0, grp1]),
        "sector_ids": np.concatenate([np.zeros(len(grp0), dtype=np.int32), np.ones(len(grp1), dtype=np.int32)]),
        "latest": n_slots - 1,
        "minutes": np.arange(570, 570 + n_slots, dtype=np.int32),
        "prices": np.full((n_slots, n_stk), 10.5, dtype=np.float32),
        "day_pct_stock": np.full((n_slots, n_stk), -1.0, dtype=np.float32),
        "vwap_bias_stock": np.full((n_slots, n_stk), -0.3, dtype=np.float32),
        "volumes": np.full((n_slots, n_stk), 1000.0, dtype=np.float32),
        "amounts": np.full((n_slots, n_stk), 10500.0, dtype=np.float32),
        "stock_tier": np.full((n_slots, n_stk), 2, dtype=np.uint8),
        "stock_phase": np.ones((n_slots, n_stk), dtype=np.uint8),
        "stock_first": np.zeros((n_slots, n_stk), dtype=np.int16),
        "stock_structure": np.full((n_slots, n_stk), 70.0, dtype=np.float32),
        "stock_timing": np.full((n_slots, n_stk), 60.0, dtype=np.float32),
        "stock_anomaly": np.full((n_slots, n_stk), 65.0, dtype=np.float32),
        "stock_vol_ratio": np.full((n_slots, n_stk), 2.0, dtype=np.float32),
        "strength": np.full((n_slots, n_stk), 1.0, dtype=np.float32),
        "cum_strength": np.full((n_slots, n_stk), 2.0, dtype=np.float32),
        "sector_score": np.tile(np.array([75.0, 40.0], dtype=np.float32), (n_slots, 1)),
        "vwap_bias": np.tile(np.array([1.2, -0.4], dtype=np.float32), (n_slots, 1)),
        "market_up_ratio": np.full(n_slots, 15.0, dtype=np.float32),
        "market_avg_pct": np.full(n_slots, -2.0, dtype=np.float32),
        "market_water_vr": np.full(n_slots, 1.06, dtype=np.float32),
        "market_water_norm_vr": np.full(n_slots, 1.09, dtype=np.float32),
        "market_water_accel": np.full(n_slots, 0.03, dtype=np.float32),
        "market_wave_phase": np.full(n_slots, 2, dtype=np.uint8),
        "market_cum_vol": np.linspace(1e6, 5e6, n_slots, dtype=np.float64),
    }
    frame["day_pct_stock"][:, :3] = 5.0
    frame["vwap_bias_stock"][:, :3] = 1.5
    frame["volumes"][:, :3] = 6000.0

    dlg = StockCatchDialog(
        lambda _d, _t, _sid: "强势延续",
        str(tmp_path / "sc_m4.json"),
        None,
    )
    try:
        dlg._requested = (frame, n_slots - 1, "盘后回放")
        dlg._refresh_stats_bar()
        assert "💧1.09x" in dlg.stats_bar.text()
        assert "放水退潮" in dlg.stats_bar.text()

        dlg.v3_pendulum_button.setChecked(True)
        assert dlg.opportunity_button.isChecked() is False
        assert dlg.model.columnCount() == 19
        assert dlg.model.rowCount() > 0
        assert "V3钟摆" in dlg.status.text()
        assert "1.09x" in dlg.status.text()

        dlg.v3_pendulum_button.setChecked(False)
        assert dlg.model.opportunity_rows is None
    finally:
        dlg.close()


def test_stock_catch_table_sorting_all_modes_and_persistence(tmp_path):
    """全模式 19 列原生表头排序验证：默认序不变、缺失值沉底、刷新保序、恢复默认排序与持久化。"""
    import numpy as np
    from PyQt6.QtCore import Qt
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    _app = QApplication.instance() or QApplication([])
    cfg_path = str(tmp_path / "sc_sort.json")
    dlg = StockCatchDialog(lambda _d, _t, _sid: "强势延续", cfg_path, None)
    try:
        assert dlg.model._sort_column == -1
        # 1. Top 10 / frame 模式：当日% (col 6) 排序且 NaN 恒沉底
        frame = {
            "day": "2026-12-25",
            "codes": ("000001", "000002", "000003"),
            "names": ("股A", "股B", "股C"),
            "day_pct_stock": np.array([[2.5, float("nan"), 9.8]], dtype=np.float32),
            "cum_strength": np.array([[1.0, 2.0, 3.0]], dtype=np.float32),
            "strength": np.array([[0.5, 0.2, 1.5]], dtype=np.float32),
            "stock_anomaly": np.array([[60.0, 50.0, 90.0]], dtype=np.float32),
            "stock_vol_ratio": np.array([[1.2, 0.8, 3.0]], dtype=np.float32),
            "stock_structure": np.array([[70.0, 60.0, 85.0]], dtype=np.float32),
            "stock_timing": np.array([[65.0, 55.0, 80.0]], dtype=np.float32),
            "stock_first": np.array([[10, 5, 2]], dtype=np.int16),
        }
        dlg.model.set_frame(frame, 0, np.array([0, 1, 2]), np.array([10, 5, 2]), np.array([12, 6, 3]))
        assert dlg.model.ids.tolist() == [0, 1, 2]
        dlg.view.sortByColumn(6, Qt.SortOrder.DescendingOrder)
        assert dlg.model.ids.tolist() == [2, 0, 1]  # 9.8, 2.5, NaN 沉底
        dlg.view.sortByColumn(6, Qt.SortOrder.AscendingOrder)
        assert dlg.model.ids.tolist() == [0, 2, 1]  # 2.5, 9.8, NaN 沉底

        # 2. 刷新数据自动保留当前排序
        dlg.model.set_frame(frame, 0, np.array([0, 1, 2]), np.array([10, 5, 2]), np.array([12, 6, 3]))
        assert dlg.model.ids.tolist() == [0, 2, 1]

        # 3. 机会/V3钟摆模式数值排序（col 13 紧凑题材分数）
        opp_rows = [
            {"code": "000001", "name": "甲", "compact_sector": "A", "compact_fs": 40.0, "day_pct": 1.0},
            {"code": "000002", "name": "乙", "compact_sector": "B", "compact_fs": 85.0, "day_pct": 5.0},
            {"code": "000003", "name": "丙", "compact_sector": "C", "compact_fs": 65.0, "day_pct": 3.0},
        ]
        dlg.model.set_opportunity_rows(opp_rows)
        dlg.view.sortByColumn(13, Qt.SortOrder.DescendingOrder)
        assert [r["code"] for r in dlg.model.opportunity_rows] == ["000002", "000003", "000001"]

        # 4. 多日跟踪模式按累计浮盈% (col 16) 数值排序
        md_rows = [
            {"code": "000001", "name": "甲", "cum_return_pct": -2.5},
            {"code": "000002", "name": "乙", "cum_return_pct": 12.3},
            {"code": "000003", "name": "丙", "cum_return_pct": 3.1},
        ]
        dlg.model.set_multiday_rows(md_rows)
        dlg.view.sortByColumn(16, Qt.SortOrder.DescendingOrder)
        assert [r["code"] for r in dlg.model.multiday_rows] == ["000002", "000003", "000001"]
        dlg.save()

        # 5. 恢复默认排序并验证持久化恢复
        dlg._reset_default_sort()
        assert dlg.model._sort_column == -1
        assert [r["code"] for r in dlg.model.multiday_rows] == ["000001", "000002", "000003"]
        dlg.view.sortByColumn(16, Qt.SortOrder.DescendingOrder)
        dlg.save()
    finally:
        dlg.close()

    # 6. 重开持久化恢复 sort_column / sort_order
    reopened = StockCatchDialog(lambda _d, _t, _sid: "强势延续", cfg_path, None)
    try:
        assert reopened.model._sort_column == 16
        assert reopened.model._sort_order == Qt.SortOrder.DescendingOrder
    finally:
        reopened.close()


def test_v3_backtest_verify_dialog_renders_ablation_and_jumps():
    """验证 V3BacktestVerifyDialog 正确解析 summary_table / BacktestTradeRecord 字段并支持双击跳转潮汐槽位。"""
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from ats.fusion.daily_position_matrix import DailyHistoryCube
    from ats.fusion.replay import load_minute_cache
    from ats.ui.market_tide_stock_catch import V3BacktestVerifyDialog

    assert callable(load_minute_cache)
    assert hasattr(DailyHistoryCube, "from_hdf5")

    from ats.fusion.tide_pendulum_backtest import STRATEGY_VARIANT_CN, format_exit_rule_cn
    assert len(STRATEGY_VARIANT_CN) == 8
    for _vk in (
        "V0_BASELINE", "V1_TAIL_FOCUS", "V3_POOL_SURGE_LOCK", "V6_LOW_BIAS_POOL_LOCK",
        "V7_RACE_KINETIC_TOP_K", "V8_WATER_COUNTER_EBB", "V9_ECOLOGY_HANDOFF_FULL", "V10_PREPLACED_TRUE_BREAK",
    ):
        assert STRATEGY_VARIANT_CN.get(_vk)
    assert format_exit_rule_cn("S1_TRAIL_TP") == "移动止盈"
    assert format_exit_rule_cn("HORIZON_T3") == "T+3到期平仓"

    _app = QApplication.instance() or QApplication([])
    dlg = V3BacktestVerifyDialog()
    jumped = []
    dlg.jump_requested.connect(lambda d, s, c: jumped.append((d, s, c)))
    try:
        mock_res = {
            "total_elapsed_sec": 3.4,
            "best_label": "V3_POOL_SURGE_LOCK",
            "signal_days": ["2026-12-22", "2026-12-24"],
            "summary_table": {
                "V0_BASELINE": {
                    "count": 100, "avg_per_day": 50.0, "win_rate_pct": 25.0,
                    "profit_factor": 0.45, "avg_net_pnl_pct": -0.8, "alpha_vs_mkt_pct": -0.2,
                    "avg_t1_high_pct": 0.9, "t1_limit_up_rate": 0.5,
                },
                "V3_POOL_SURGE_LOCK": {
                    "count": 40, "avg_per_day": 20.0, "win_rate_pct": 43.0,
                    "profit_factor": 1.05, "avg_net_pnl_pct": 0.043, "alpha_vs_mkt_pct": 0.232,
                    "avg_t1_high_pct": 1.75, "t1_limit_up_rate": 2.5,
                },
            },
            "variants": {
                "V0_BASELINE": {"trades": []},
                "V3_POOL_SURGE_LOCK": {
                    "trades": [
                        {
                            "signal_date": "2026-12-24", "entry_hhmm": "14:55",
                            "code": "002645", "name": "华宏科技", "escape_type": "E1_SHAKEOUT",
                            "sector_name": "稀土永磁", "entry_price": 12.31, "net_wave_pnl_pct": 9.85,
                            "exit_rule": "S1_TRAIL_TP",
                        },
                        {
                            "signal_date": "2026-12-24", "entry_hhmm": "14:56",
                            "code": "000002", "name": "万科A", "escape_type": "⚡引领冲关",
                            "sector_name": "房地产", "entry_price": 8.50, "net_wave_pnl_pct": 2.10,
                            "exit_rule": "HORIZON_T3",
                        },
                    ],
                },
            },
        }
        dlg._on_done(mock_res)
        assert dlg.tbl_variants.isSortingEnabled() is True
        assert dlg.tbl_trades.isSortingEnabled() is True
        assert dlg.tbl_variants.rowCount() == 2
        assert dlg.tbl_variants.item(0, 0).text() == "V0 · 全市场基线"
        assert dlg.tbl_variants.item(1, 0).text() == "★ V3 · 异动池冲高锁盈"
        assert "V3_POOL_SURGE_LOCK" in dlg.tbl_variants.item(1, 0).toolTip()
        assert "V3 · 异动池冲高锁盈" in dlg.lbl_state.text()
        assert "V3 · 异动池冲高锁盈" in dlg.lbl_trades_hint.text()
        assert dlg.tbl_variants.item(1, 3).text() == "1.05"
        assert dlg.tbl_trades.rowCount() == 2
        assert dlg.tbl_trades.item(0, 2).text() == "002645"
        assert dlg.tbl_trades.item(0, 4).text() == "🎯黄金坑逃逸"
        assert dlg.tbl_trades.item(0, 4).toolTip() == "E1_SHAKEOUT"
        assert "移动止盈" in dlg.tbl_trades.item(0, 7).toolTip()
        assert dlg.tbl_trades.item(1, 4).text() == "⚡引领冲关"
        assert "T+3到期平仓" in dlg.tbl_trades.item(1, 7).toolTip()
        dlg._on_trade_double_clicked(0, 0)
        assert len(jumped) == 1
        assert jumped[0][0] == "2026-12-24"
        assert jumped[0][1] > 200
        assert jumped[0][2] == "002645"

        # 汇总表按数值排序（样本数 100 > 40，盈亏比 1.05 > 0.45）且选中行仍准确加载对应方案流水
        dlg.tbl_variants.sortByColumn(1, Qt.SortOrder.DescendingOrder)
        assert dlg.tbl_variants.item(0, 0).text() == "V0 · 全市场基线"
        dlg.tbl_variants.selectRow(0)
        assert "V0 · 全市场基线" in dlg.lbl_trades_hint.text()
        assert dlg.tbl_trades.rowCount() == 0

        dlg.tbl_variants.sortByColumn(3, Qt.SortOrder.DescendingOrder)
        assert dlg.tbl_variants.item(0, 0).text() == "★ V3 · 异动池冲高锁盈"
        dlg.tbl_variants.selectRow(0)
        assert "V3 · 异动池冲高锁盈" in dlg.lbl_trades_hint.text()
        assert dlg.tbl_trades.rowCount() == 2

        # 成交流水表按真实数值排序（含多位数正负百分比）且双击排序后的第 0 行准确跳转绑定股票
        sort_res = {
            "total_elapsed_sec": 1.0,
            "best_label": "V3_POOL_SURGE_LOCK",
            "signal_days": ["2026-12-24"],
            "summary_table": {"V3_POOL_SURGE_LOCK": {"count": 4, "avg_per_day": 4.0, "win_rate_pct": 50.0, "profit_factor": 1.1, "avg_net_pnl_pct": 0.0, "alpha_vs_mkt_pct": 0.0, "avg_t1_high_pct": 1.0, "t1_limit_up_rate": 0.0}},
            "variants": {
                "V3_POOL_SURGE_LOCK": {
                    "trades": [
                        {"signal_date": "2026-12-24", "entry_hhmm": "10:00", "code": "000010", "name": "股A", "escape_type": "E1_SHAKEOUT", "sector_name": "板块A", "entry_price": 10.0, "net_wave_pnl_pct": -1.20},
                        {"signal_date": "2026-12-24", "entry_hhmm": "10:05", "code": "000020", "name": "股B", "escape_type": "E1_SHAKEOUT", "sector_name": "板块B", "entry_price": 2.08, "net_wave_pnl_pct": -10.50},
                        {"signal_date": "2026-12-24", "entry_hhmm": "10:10", "code": "000030", "name": "股C", "escape_type": "E1_SHAKEOUT", "sector_name": "板块C", "entry_price": 15.2, "net_wave_pnl_pct": 2.10},
                        {"signal_date": "2026-12-24", "entry_hhmm": "10:15", "code": "000040", "name": "股D", "escape_type": "E1_SHAKEOUT", "sector_name": "板块D", "entry_price": 9.8, "net_wave_pnl_pct": 9.85},
                    ],
                },
            },
        }
        dlg._on_done(sort_res)
        dlg.tbl_trades.sortByColumn(7, Qt.SortOrder.AscendingOrder)
        assert dlg.tbl_trades.item(0, 2).text() == "000020"
        assert dlg.tbl_trades.item(0, 7).text() == "-10.50%"
        dlg.tbl_trades.sortByColumn(7, Qt.SortOrder.DescendingOrder)
        assert dlg.tbl_trades.item(0, 2).text() == "000040"
        assert dlg.tbl_trades.item(0, 7).text() == "+9.85%"
        jumped.clear()
        dlg._on_trade_double_clicked(0, 0)
        assert len(jumped) == 1 and jumped[0][2] == "000040"

        # 超过 _MAX_TRADES_DISPLAY 时按扣费盈亏%降序能将尾部极值拉到第 0 行
        many_trades = [
            {"signal_date": "2026-12-24", "entry_hhmm": "10:00", "code": f"{i:06d}", "name": f"股{i}", "escape_type": "E1_SHAKEOUT", "sector_name": "测试", "entry_price": 10.0, "net_wave_pnl_pct": 0.1}
            for i in range(dlg._MAX_TRADES_DISPLAY + 10)
        ]
        many_trades[-1]["code"] = "600999"
        many_trades[-1]["net_wave_pnl_pct"] = 19.99
        big_res = {
            "total_elapsed_sec": 1.0,
            "best_label": "V0_BASELINE",
            "signal_days": ["2026-12-24"],
            "summary_table": {"V0_BASELINE": {"count": len(many_trades), "avg_per_day": float(len(many_trades)), "win_rate_pct": 50.0, "profit_factor": 1.0, "avg_net_pnl_pct": 0.1, "alpha_vs_mkt_pct": 0.0, "avg_t1_high_pct": 1.0, "t1_limit_up_rate": 0.0}},
            "variants": {"V0_BASELINE": {"trades": many_trades}},
        }
        dlg._on_done(big_res)
        dlg.tbl_trades.sortByColumn(7, Qt.SortOrder.DescendingOrder)
        assert dlg.tbl_trades.item(0, 2).text() == "600999"
        assert dlg.tbl_trades.item(0, 7).text() == "+19.99%"

        # 排序后双击第 0 行应自动打开/更新多周期预览窗并传递排序后的成交与同序 sibling_items
        dlg._on_trade_double_clicked(0, 0)
        assert dlg._preview_dialog is not None
        assert dlg._preview_dialog._code == "600999"
        assert dlg._preview_dialog._v3_context["trade"]["code"] == "600999"
        assert dlg._preview_dialog._sibling_items[0]["code"] == "600999"
        assert "600999" in dlg._preview_dialog.lbl_v3_info.text()

        # 兼容旧结构（无 trades 键时）回退合并去重 notable_cases / top_winners / top_losers；显式 [] 则保持空列表
        legacy_res = {
            "total_elapsed_sec": 1.0,
            "best_label": "LEGACY",
            "signal_days": ["2026-12-24"],
            "summary_table": {"LEGACY": {"count": 2, "avg_per_day": 2.0, "win_rate_pct": 50.0, "profit_factor": 1.2, "avg_net_pnl_pct": 0.5, "alpha_vs_mkt_pct": 0.2, "avg_t1_high_pct": 1.5, "t1_limit_up_rate": 0.0}},
            "variants": {
                "LEGACY": {
                    "notable_cases": [{"signal_date": "2026-12-24", "entry_hhmm": "14:55", "code": "002645", "name": "华宏科技", "escape_type": "E1_SHAKEOUT", "sector_name": "稀土永磁", "entry_price": 12.31, "net_wave_pnl_pct": 4.84}],
                    "top_winners": [{"signal_date": "2026-12-24", "entry_hhmm": "14:55", "code": "002645", "name": "华宏科技", "escape_type": "E1_SHAKEOUT", "sector_name": "稀土永磁", "entry_price": 12.31, "net_wave_pnl_pct": 4.84}],
                    "top_losers": [{"signal_date": "2026-12-24", "entry_hhmm": "13:33", "code": "000001", "name": "平安银行", "escape_type": "E3_BOTTOM_SNAP", "sector_name": "银行", "entry_price": 10.50, "net_wave_pnl_pct": -1.20}],
                },
            },
        }
        dlg._on_done(legacy_res)
        assert dlg.tbl_trades.rowCount() == 2
        assert "共 2 笔" in dlg.lbl_trades_hint.text()

        explicit_empty_res = {
            "total_elapsed_sec": 1.0,
            "best_label": "EMPTY",
            "signal_days": ["2026-12-24"],
            "summary_table": {"EMPTY": {"count": 0, "avg_per_day": 0.0, "win_rate_pct": 0.0, "profit_factor": 0.0, "avg_net_pnl_pct": 0.0, "alpha_vs_mkt_pct": 0.0, "avg_t1_high_pct": 0.0, "t1_limit_up_rate": 0.0}},
            "variants": {
                "EMPTY": {
                    "trades": [],
                    "notable_cases": [{"signal_date": "2026-12-24", "entry_hhmm": "14:55", "code": "002645", "name": "华宏科技", "escape_type": "E1_SHAKEOUT", "sector_name": "稀土永磁", "entry_price": 12.31, "net_wave_pnl_pct": 4.84}],
                },
            },
        }
        dlg._on_done(explicit_empty_res)
        assert dlg.tbl_trades.rowCount() == 0
        assert "共 0 笔" in dlg.lbl_trades_hint.text()
    finally:
        dlg.close()


def test_follow_multiperiod_preview_dialog_v3_signals_and_shortcuts():
    """验证 V3 信号注入（分时/日线不污染原字典）与 FollowMultiPeriodPreviewDialog 异步加载、切周期与翻股。"""
    import time
    from PyQt6.QtWidgets import QApplication
    from ats.execution_follow.contracts import IntradayBar
    from ats.ui.follow_strategy_manager_dialog import (
        FollowMultiPeriodPreviewDialog,
        inject_v3_signals_into_chart_payload,
    )

    # 1. 分时模式与日线模式注入 V3 买/退胶囊且不原地修改原字典
    base_intraday = {
        "chart_mode": "intraday",
        "dates": ["2026-12-23", "2026-12-23", "2026-12-24", "2026-12-24"],
        "hhmms": ["10:00", "14:55", "09:45", "14:30"],
        "prices": [10.0, 10.2, 10.8, 10.5],
        "chart_signals": [],
    }
    trade_ctx = {
        "trade": {
            "signal_date": "2026-12-23",
            "entry_hhmm": "14:55",
            "entry_price": 10.2,
            "exit_date": "2026-12-24",
            "exit_hhmm": "09:45",
            "exit_rule": "S1_TRAIL_TP",
            "net_wave_pnl_pct": 5.88,
        }
    }
    out_i = inject_v3_signals_into_chart_payload(base_intraday, trade_ctx)
    assert len(base_intraday["chart_signals"]) == 0
    assert len(out_i["chart_signals"]) == 2
    assert out_i["chart_signals"][0]["kind"] == "BUY_REAL" and out_i["chart_signals"][0]["idx"] == 1
    assert out_i["chart_signals"][1]["kind"] == "SELL_S1" and out_i["chart_signals"][1]["idx"] == 2
    assert "移动止盈" in out_i["chart_signals"][1]["label"]

    base_day = {
        "chart_mode": "day",
        "dates": ["2026-12-22", "2026-12-23", "2026-12-24"],
        "prices": [9.8, 10.2, 9.6],
        "chart_signals": [],
    }
    out_d = inject_v3_signals_into_chart_payload(base_day, {
        "trade": {**trade_ctx["trade"], "net_wave_pnl_pct": -5.88, "exit_rule": "S3_HARD_STOP"}
    })
    assert len(base_day["chart_signals"]) == 0
    assert out_d["chart_signals"][0]["kind"] == "BUY_REAL" and out_d["chart_signals"][0]["idx"] == 1
    assert out_d["chart_signals"][1]["kind"] == "SELL_S2" and out_d["chart_signals"][1]["idx"] == 2

    # 2. Mock Feed 验证异步多周期加载、V3 信息条渲染、A/D 切周期与 ↑↓ 翻股
    class _MockFeed:
        def load_daily_context(self, _c, full=False):
            return None

        def load_multiday_bars(self, code, max_days=10):
            base_px = 10.0 if code == "002645" else 20.0
            bars = []
            ts_v = 1766450000.0
            for d in ("2026-12-23", "2026-12-24"):
                for hm, off in (("09:35", 0.0), ("10:30", 0.2), ("14:55", 0.5)):
                    ts_v += 60.0
                    px = base_px + off
                    bars.append(IntradayBar(
                        ts=ts_v, date=d, hhmm=hm,
                        open=px, high=px + 0.05, low=px - 0.05, close=px,
                        volume=1000.0, amount=px * 1000.0, vwap=base_px + off * 0.5,
                    ))
            return bars

        def fetch_multiday_intraday_from_tdx(self, _c, days=10):
            return []

        def fetch_today_minute_bars(self, _c):
            return []

        def load_daily_kline_payload(self, code, dl=120, pos=None):
            return {
                "chart_mode": "day",
                "code": code,
                "name": "测试股",
                "dates": ["2026-12-22", "2026-12-23", "2026-12-24"],
                "opens": [9.9, 10.1, 10.3],
                "highs": [10.1, 10.4, 10.6],
                "lows": [9.8, 10.0, 10.2],
                "prices": [10.0, 10.3, 10.5],
                "chart_signals": [],
            }

    app = QApplication.instance() or QApplication([])
    dlg = FollowMultiPeriodPreviewDialog(feed=_MockFeed())
    try:
        siblings = [
            {
                "code": "002645", "name": "华宏科技",
                "v3_context": {"source": "backtest", "variant_cn": "V9 · 生态接替全闭环", "trade": {**trade_ctx["trade"], "code": "002645", "sector_name": "稀土永磁", "sector_fs": 72.0, "score": 88.0, "escape_type": "E1_SHAKEOUT"}},
            },
            {
                "code": "000001", "name": "平安银行",
                "v3_context": {"source": "catcher_v3", "v3_info": {"compact_sector": "银行", "base_stage": "蓄势", "kinetic_label": "🚀率先冒头", "race_rank": 3, "first_mover_order": 1, "water_wave": "放水涨潮", "trigger_break_px": 11.2, "stop_px": 10.5, "tp1_px": 12.1}},
            },
        ]
        dlg.inspect_stock("002645", "华宏科技", v3_context=siblings[0]["v3_context"], sibling_items=siblings, current_idx=0, period_mode="10d")
        for _ in range(40):
            app.processEvents()
            if len(dlg.mini_chart._payload.get("prices") or ()) >= 6:
                break
            time.sleep(0.02)
        assert len(dlg.mini_chart._payload.get("prices") or ()) == 6
        assert any(s.get("kind") == "BUY_REAL" for s in (dlg.mini_chart._payload.get("chart_signals") or ()))
        assert "V9 · 生态接替全闭环" in dlg.lbl_v3_info.text()
        assert dlg._cost_price == pytest.approx(10.2)

        # A/D 切周期：10d -> 20d -> day
        assert dlg._rotate_period(1) == "20d"
        assert dlg._rotate_period(1) == "day"
        for _ in range(40):
            app.processEvents()
            if dlg.mini_chart._payload.get("chart_mode") == "day":
                break
            time.sleep(0.02)
        assert dlg.mini_chart._payload.get("chart_mode") == "day"

        # ↓ 翻股至 V3 捕手上下文并验证预埋红线绑定
        dlg._step_sibling(1)
        assert dlg._code == "000001"
        assert "潮汐V3" in dlg.lbl_v3_info.text()
        assert "11.20" in dlg.lbl_v3_info.text() and "10.50" in dlg.lbl_v3_info.text()
        assert dlg._cost_price == pytest.approx(11.2)
        assert dlg._inval_price == pytest.approx(10.5)
    finally:
        dlg.close()


def test_follow_multiperiod_preview_layout_persistence_and_shared_reuse(tmp_path):
    """验证 FollowMultiPeriodPreviewDialog 位置/周期/置顶持久化恢复、最小化还原及全局单实例复用。"""
    import json
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from ats.ui import follow_strategy_manager_dialog as fmd

    _app = QApplication.instance() or QApplication([])
    layout_file = tmp_path / "preview_layout.json"
    old_shared = fmd._SHARED_FOLLOW_PREVIEW_DIALOG
    fmd._SHARED_FOLLOW_PREVIEW_DIALOG = None
    try:
        # 1. 首次创建并修改位置/尺寸/周期/置顶 -> 关闭同步持久化
        dlg1 = fmd.get_shared_follow_multiperiod_preview(layout_config_path=layout_file)
        dlg1.setGeometry(120, 90, 980, 620)
        dlg1._set_chart_mode("5d")
        dlg1._toggle_stay_on_top()
        dlg1.close()

        assert layout_file.is_file()
        raw = layout_file.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        saved = json.loads(raw.decode("utf-8"))
        assert saved["w"] == 980 and saved["h"] == 620
        assert saved["chart_mode"] == "5d"
        assert saved["stays_on_top"] is True

        # 2. 新实例自动恢复持久化位置、尺寸、周期与置顶态
        dlg2 = fmd.FollowMultiPeriodPreviewDialog(layout_config_path=layout_file)
        try:
            assert dlg2.width() == 980 and dlg2.height() == 620
            assert dlg2._chart_mode == "5d"
            assert dlg2._stays_on_top is True
            assert bool(dlg2.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        finally:
            dlg2.close()

        # 3. 共享单实例复用 & 最小化后自动还原置前
        s1 = fmd.get_shared_follow_multiperiod_preview(layout_config_path=layout_file)
        s1.inspect_stock("002645", "华宏科技", v3_context={"source": "catcher_v3", "v3_info": {}})
        s1.setWindowState(s1.windowState() | Qt.WindowState.WindowMinimized)
        s2 = fmd.get_shared_follow_multiperiod_preview()
        assert s2 is s1
        s2.inspect_stock("000001", "平安银行", v3_context={"source": "catcher_v3", "v3_info": {}})
        assert not s2.isMinimized()
        assert s2._code == "000001"
        s1.close()
    finally:
        fmd._SHARED_FOLLOW_PREVIEW_DIALOG = old_shared


def test_v3_cross_day_rollover_alignment_cold_start_and_npz_cleanup(tmp_path):
    """全面闭环测试：跨日清零、乱序不等长 DPM 精确对齐、盘中冷启静默预热、.npz 新鲜度校验与清理、Feed 跨日驱逐。"""
    import os
    import time
    from types import SimpleNamespace
    import numpy as np
    from ats.execution_follow.ramdisk_tdx_feed import RamdiskTdxDataFeed
    from ats.fusion.catcher_alignment import CatcherAlignmentEngine, CatcherMultiDayLedger
    from ramdisk_governor import RamDiskStorageGovernor

    # 1. 跨日清零与未开潮汐窗防污染
    eng = CatcherAlignmentEngine(ledger=CatcherMultiDayLedger(str(tmp_path / "ledger.json"), persist_enabled=False))
    eng._v3_day = "2026-12-24"
    eng._v3_last_handoff_text = "🌊接替:昨日题材(88)"
    eng._v3_stock_cache["000001"] = {"kinetic_label": "⚡引领冲关", "compact_sector": "昨日板块"}
    eng._v3_handoff_events.append({"new_sector": "昨日题材"})
    eng._v3_water_snap = {"wave_label": "🔥放水涨潮"}
    prev_rev = eng.data_revision

    rolled = eng.prepare_trading_day("2026-12-25")
    assert rolled is True
    assert eng._v3_day == "2026-12-25"
    assert eng._v3_last_handoff_text == ""
    assert eng._v3_stock_cache == {}
    assert eng._v3_handoff_events == []
    assert eng._v3_water_snap is None
    assert eng.data_revision > prev_rev

    # 2. DPM 乱序且不等长时严格按 code 对齐 + set_daily_position_matrix 递增 data_revision
    dpm = SimpleNamespace(
        asof_date="2026-12-25",
        source_last_date="2026-12-24",
        codes=("000003", "000002", "000001"),
        avg_vol_5d=np.array([3000.0, 2000.0, 1000.0], dtype=np.float32),
        bias20_prev_pct=np.array([3.3, 2.2, 1.1], dtype=np.float32),
        red_circle_ok=np.array([False, False, True], dtype=bool),
        yellow_wake_flag=np.array([False, False, False], dtype=bool),
        plat_lo=np.array([0.0, 0.0, 9.5], dtype=np.float32),
        trigger_break_px=np.array([0.0, 0.0, 10.5], dtype=np.float32),
        stop_px=np.array([0.0, 0.0, 9.5], dtype=np.float32),
        tp1_px=np.array([0.0, 0.0, 11.5], dtype=np.float32),
    )
    rev_before = eng.data_revision
    eng.set_daily_position_matrix("2026-12-25", dpm, is_stale=False)
    assert eng.data_revision > rev_before
    aligned_av5 = eng._align_dpm_array("2026-12-25", ("000001", "999999", "000003"), "avg_vol_5d", default=0.0)
    aligned_b20 = eng._align_dpm_array("2026-12-25", ("000001", "999999", "000003"), "bias20_prev_pct", default=0.0)
    np.testing.assert_allclose(aligned_av5, [1000.0, 0.0, 3000.0])
    np.testing.assert_allclose(aligned_b20, [1.1, 0.0, 3.3], atol=1e-5)

    # 3. .npz 滞后或缺少三段式字段时拒用
    assert eng._is_dpm_valid_for_day(dpm, "2026-12-25", "2026-12-24") is True
    assert eng._is_dpm_valid_for_day(dpm, "2026-12-25", "2026-12-25") is False
    stale_dpm = SimpleNamespace(**{**vars(dpm), "source_last_date": "2026-12-23"})
    assert eng._is_dpm_valid_for_day(stale_dpm, "2026-12-25", "2026-12-24") is False
    no_v3_dpm = SimpleNamespace(**{**vars(dpm), "red_circle_ok": None})
    assert eng._is_dpm_valid_for_day(no_v3_dpm, "2026-12-25", "2026-12-24") is False

    # 4. 盘中冷启动首帧落在 slot=35 时静默预热前序槽位，确保 rank 历史含 30m 前基线且不误发历史事件
    t_slots, n_stk = 40, 6
    codes = tuple(f"00000{i}" for i in range(1, n_stk + 1))
    sectors = ("测试板块",)
    prices = np.full((t_slots, n_stk), 10.0, dtype=np.float32)
    pct = np.linspace(0.0, 3.0, t_slots, dtype=np.float32)[:, None] * np.linspace(0.2, 1.5, n_stk, dtype=np.float32)[None, :]
    vb = pct * 0.4
    vol = np.full((t_slots, n_stk), 1000.0, dtype=np.float32)
    amt = vol * prices
    frame = {
        "day": "2026-12-25",
        "codes": codes,
        "names": codes,
        "sectors": sectors,
        "groups": (tuple(range(n_stk)),),
        "stock_ids": np.arange(n_stk, dtype=np.int32),
        "sector_ids": np.zeros(n_stk, dtype=np.int32),
        "minutes": np.arange(570, 570 + t_slots, dtype=np.int32),
        "prices": prices,
        "day_pct_stock": pct,
        "vwap_bias_stock": vb,
        "volumes": vol,
        "amounts": amt,
        "stock_close_pos": np.full((t_slots, n_stk), 0.7, dtype=np.float32),
        "stock_obv_strong": np.ones((t_slots, n_stk), dtype=np.uint8),
        "latest": 35,
    }
    eng._v3_live_slot = -1
    eng._v3_rank_vb_hist.clear()
    eng._v3_emitted_kinetic.clear()
    eng._step_v3_frame(frame, 35, "2026-12-25", emit_events=True)
    assert eng._v3_live_slot == 35
    assert 5 in eng._v3_rank_vb_hist  # 35 - 30 = 5 已被静默预热

    # 5. RamdiskTdxDataFeed 跨日自动淘汰过期缓存键
    feed = RamdiskTdxDataFeed()
    feed._daily_cache[("000001", "2026-12-24", False)] = object()
    feed._daily_cache[("000001", "2026-12-25", False)] = object()
    feed._daily_kline_cache[("000001", "2026-12-24", 120)] = object()
    feed._daily_kline_cache[("000001", "2026-12-25", 120)] = object()
    feed._tdx_multiday_cache[("000001", 10, "2026-12-24")] = []
    feed._tdx_multiday_cache[("000001", 10, "2026-12-25")] = []
    with feed._lock:
        feed._prune_stale_day_caches_locked("2026-12-25")
    assert ("000001", "2026-12-24", False) not in feed._daily_cache
    assert ("000001", "2026-12-25", False) in feed._daily_cache
    assert ("000001", "2026-12-24", 120) not in feed._daily_kline_cache
    assert ("000001", "2026-12-25", 120) in feed._daily_kline_cache
    assert ("000001", 10, "2026-12-24") not in feed._tdx_multiday_cache
    assert ("000001", 10, "2026-12-25") in feed._tdx_multiday_cache
    feed.close()

    # 6. RamdiskGovernor 自动清理前日 daily_pos_matrix_*.npz 及过期 .npz.tmp，保留今日
    rd = tmp_path / "rd"
    rd.mkdir()
    old_npz = rd / "daily_pos_matrix_2026-12-24.npz"
    today_npz = rd / "daily_pos_matrix_2026-12-25.npz"
    old_tmp = rd / "daily_pos_matrix_2026-12-25.npz.tmp"
    old_npz.write_bytes(b"old")
    today_npz.write_bytes(b"today")
    old_tmp.write_bytes(b"tmp")
    now_ts = time.time()
    os.utime(old_tmp, (now_ts - 900.0, now_ts - 900.0))

    gov = RamDiskStorageGovernor(ramdisk_root=str(rd), sync_global_bypass=False)
    res_npz = gov.cleanup_stale_v3_npz("2026-12-25", now=now_ts)
    assert res_npz["removed_files"] == 2
    assert not old_npz.exists()
    assert not old_tmp.exists()
    assert today_npz.exists()


def test_stock_catch_v3_refresh_preserves_focus_selection_scroll_and_defers_reorder(tmp_path):
    """验证 StockCatchDialog 在 V3钟摆+排序态下：同序刷新零重置、重排精准保选中/列/焦点、活跃浏览期暂缓重排、StockTableModel 零重置。"""
    import time
    from unittest.mock import patch
    import numpy as np
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QApplication

    from ats.fusion.catcher_alignment import CatcherAlignmentEngine
    from ats.ui.market_tide_dialog import TideStockModel
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    app = QApplication.instance() or QApplication([])

    def _make_v3_rows(rev_idx: int, reorder: bool = False):
        if not reorder:
            return [
                {"code": "301148", "name": "嘉戎技术", "day_pct": 13.5 + rev_idx * 0.1, "vwap_bias": 3.2, "price": 58.81 + rev_idx * 0.05, "v3_momentum": 92},
                {"code": "300068", "name": "ST南都", "day_pct": 10.94, "vwap_bias": 1.8, "price": 1.37, "v3_momentum": 98},
                {"code": "301190", "name": "善水科技", "day_pct": 10.91, "vwap_bias": 3.7, "price": 26.65, "v3_momentum": 75},
                {"code": "301565", "name": "中仑新材", "day_pct": 10.80, "vwap_bias": 0.8, "price": 14.60, "v3_momentum": 60},
                {"code": "600241", "name": "时代万恒", "day_pct": 10.06, "vwap_bias": 4.0, "price": 6.99, "v3_momentum": 94},
            ]
        return [
            {"code": "688999", "name": "新龙头", "day_pct": 18.0, "vwap_bias": 5.0, "price": 40.0, "v3_momentum": 99},
            {"code": "600241", "name": "时代万恒", "day_pct": 12.2, "vwap_bias": 4.1, "price": 7.12, "v3_momentum": 95},
            {"code": "301148", "name": "嘉戎技术", "day_pct": 11.1, "vwap_bias": 2.9, "price": 57.5, "v3_momentum": 90},
            {"code": "300068", "name": "ST南都", "day_pct": 10.94, "vwap_bias": 1.8, "price": 1.37, "v3_momentum": 98},
            {"code": "301190", "name": "善水科技", "day_pct": 10.91, "vwap_bias": 3.7, "price": 26.65, "v3_momentum": 75},
        ]

    class _FakeEng:
        def __init__(self):
            self.data_revision = 1
            self.rows = _make_v3_rows(0, reorder=False)

        def build_v3_pendulum_view(self, frame=None, slot=None, limit=60):
            return {"rows": list(self.rows), "day": "2026-12-28", "clock": "10:12", "v3_summary": {}}

        def get_tracked_rows(self, only_strong=False):
            return []

    fake_eng = _FakeEng()
    cfg_path = str(tmp_path / "catch_cfg.json")
    dlg = StockCatchDialog(lambda _d, _s, _i: "", cfg_path, None)
    try:
        dlg.show()
        dlg.v3_pendulum_button.setChecked(True)
        with patch.object(CatcherAlignmentEngine, "get_instance", return_value=fake_eng), patch.object(
            QApplication, "mouseButtons", return_value=Qt.MouseButton.NoButton
        ):
            dlg._render(force=True)
            # 按第 6 列（当日%）降序排序，并选中第 7 列（市场超额）的 301190 善水科技
            dlg.model.sort(6, Qt.SortOrder.DescendingOrder)
            row_301190 = dlg.model.find_row_by_code("301190")
            assert row_301190 is not None
            dlg.view.setCurrentIndex(dlg.model.index(row_301190, 7))
            dlg.view.setFocus(Qt.FocusReason.OtherFocusReason)
            app.processEvents()

            resets = []
            changes = []
            dlg.model.modelReset.connect(lambda: resets.append(1))
            dlg.model.dataChanged.connect(lambda *_: changes.append(1))

            # 1) 同序数值刷新（data_revision 推进，价格变化）-> 零 modelReset，仅 dataChanged，选中/列/焦点全保
            fake_eng.data_revision = 2
            fake_eng.rows = _make_v3_rows(1, reorder=False)
            dlg._render(force=False)
            assert len(resets) == 0
            assert len(changes) >= 1
            assert dlg._selected_code() == "301190"
            assert dlg.view.currentIndex().column() == 7

            # 2) 用户刚按下方向键（活跃浏览保护窗内）发生后台重排 -> 自动暂缓重排，避免跳行
            key_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
            dlg.eventFilter(dlg.view, key_ev)
            fake_eng.data_revision = 3
            fake_eng.rows = _make_v3_rows(2, reorder=True)
            dlg._render(force=False)
            assert len(resets) == 0
            assert dlg.model.find_row_by_code("688999") is None

            # 3) 保护窗过期后刷新 -> 在已排序展示态中精准恢复 301190 与第 7 列
            dlg._last_user_nav_mono = time.monotonic() - 5.0
            dlg._render(force=False)
            assert len(resets) == 1
            assert dlg._selected_code() == "301190"
            assert dlg.view.currentIndex().column() == 7
            assert dlg.view.currentIndex().row() == dlg.model.find_row_by_code("301190")
            assert dlg.model.find_row_by_code("688999") == 0

            # 4) 验证主表 TideStockModel.set_frame() 同 ids 刷新不触发 modelReset
            st_model = TideStockModel()
            f1 = {"codes": ("000001", "000002"), "names": ("A", "B"), "prices": np.zeros((2, 2)), "latest": 1}
            f2 = {"codes": ("000001", "000002"), "names": ("A", "B"), "prices": np.ones((2, 2)), "latest": 1}
            st_resets = []
            st_changes = []
            st_model.modelReset.connect(lambda: st_resets.append(1))
            st_model.dataChanged.connect(lambda *_: st_changes.append(1))
            st_model.set_frame(f1, 0, np.array([0, 1]), ())
            assert len(st_resets) == 1
            st_model.set_frame(f2, 1, np.array([0, 1]), ())
            assert len(st_resets) == 1
            assert len(st_changes) == 1
    finally:
        dlg.close()



def test_v3_replay_isolation_async_dpm_rewarm_and_water_cache(tmp_path):
    """二次审核收口验证：回放不污染当日状态机、异步底座后到静默重预热、水量不缓存0.0、早盘seed隔离昨日bar。"""
    import time
    from types import SimpleNamespace
    import numpy as np
    from ats.execution_follow.contracts import IntradayBar
    from ats.execution_follow.feature_engine import IncrementalVWAPFeatureEngine
    from ats.fusion.catcher_alignment import CatcherAlignmentEngine, CatcherMultiDayLedger
    from ats.fusion.market_tide import TideDay

    # 1. P1-A: 今日实盘运行态不被昨日回放 update_tide_frame / prepare_trading_day 乒乓清空
    eng = CatcherAlignmentEngine(ledger=CatcherMultiDayLedger(str(tmp_path / "ledger.json"), persist_enabled=False))
    t_slots, n_stk = 40, 6
    codes = tuple(f"00000{i}" for i in range(1, n_stk + 1))
    sectors = ("主线A",)
    prices = np.full((t_slots, n_stk), 10.0, dtype=np.float32)
    pct = np.linspace(0.0, 4.0, t_slots, dtype=np.float32)[:, None] * np.linspace(0.2, 1.5, n_stk, dtype=np.float32)[None, :]
    vb = pct * 0.4
    vol = np.full((t_slots, n_stk), 1000.0, dtype=np.float32)
    amt = vol * prices
    base_frame = {
        "codes": codes,
        "names": codes,
        "sectors": sectors,
        "groups": (tuple(range(n_stk)),),
        "stock_ids": np.arange(n_stk, dtype=np.int32),
        "sector_ids": np.zeros(n_stk, dtype=np.int32),
        "minutes": np.arange(570, 570 + t_slots, dtype=np.int32),
        "prices": prices,
        "day_pct_stock": pct,
        "vwap_bias_stock": vb,
        "volumes": vol,
        "amounts": amt,
        "stock_close_pos": np.full((t_slots, n_stk), 0.7, dtype=np.float32),
        "stock_obv_strong": np.ones((t_slots, n_stk), dtype=np.uint8),
        "latest": 35,
    }
    today_frame = {**base_frame, "day": "2026-12-25"}
    eng._step_v3_frame(today_frame, 35, "2026-12-25", emit_events=True)
    eng._v3_emitted_kinetic.add(("2026-12-25", "000006", 2))
    assert eng._v3_day == "2026-12-25"
    assert eng._v3_live_slot == 35
    assert eng._v3_warmed_with_dpm is False

    # 旧日期 prepare_trading_day 与 is_replay=True update_tide_frame 均不得清空或倒退今日状态
    assert eng.prepare_trading_day("2026-12-24") is False
    yday_frame = {**base_frame, "day": "2026-12-24"}
    eng.update_tide_frame(yday_frame, 20, is_replay=True, now=time.time())
    assert eng._v3_day == "2026-12-25"
    assert eng._v3_live_slot == 35
    assert ("2026-12-25", "000006", 2) in eng._v3_emitted_kinetic

    # 2. P1-B: 异步底座晚到后自动触发一次带真实底座的静默重预热，且保留已播键不重发
    dpm = SimpleNamespace(
        asof_date="2026-12-25",
        source_last_date="2026-12-24",
        codes=codes,
        avg_vol_5d=np.full(n_stk, 100000.0, dtype=np.float32),
        bias20_prev_pct=np.zeros(n_stk, dtype=np.float32),
        red_circle_ok=np.array([False, False, False, False, False, True], dtype=bool),
        yellow_wake_flag=np.array([False, False, False, False, False, True], dtype=bool),
        plat_lo=np.full(n_stk, 9.5, dtype=np.float32),
        trigger_break_px=np.full(n_stk, 10.5, dtype=np.float32),
        stop_px=np.full(n_stk, 9.5, dtype=np.float32),
        tp1_px=np.full(n_stk, 11.5, dtype=np.float32),
    )
    eng.set_daily_position_matrix("2026-12-25", dpm, is_stale=False)
    assert eng._v3_need_rewarm is True
    _h, k_evts = eng._step_v3_frame(today_frame, 35, "2026-12-25", emit_events=True)
    assert eng._v3_need_rewarm is False
    assert eng._v3_warmed_with_dpm is True
    assert eng._v3_live_slot == 35
    assert ("2026-12-25", "000006", 2) in eng._v3_emitted_kinetic
    assert not any(e.get("code") == "000006" and e.get("kind") == "V3_K2_CHARGE" for e in k_evts)

    # 3. P2-A: TideDay._prev_market_full_vol() 绝不缓存 0.0
    members = {c: (c, "主线A") for c in codes}
    td = TideDay("2026-12-25", members, "2026-12-25")
    assert td._prev_market_full_vol() == 0.0
    assert not np.isfinite(td._prev_mkt_full_vol_cache)
    td.prev_avg_bar_vol[:] = 100.0
    assert td._prev_market_full_vol() > 0.0

    # 4. P2-C: 次日早盘尚无当日 1m bar 时，seed_multiday_bars 显式传 trade_date 不把昨日 bar 塞入 today_bars
    fe = IncrementalVWAPFeatureEngine()
    yday_bars = [
        IntradayBar(ts=1766540000.0 + i * 60.0, date="2026-12-24", hhmm=f"10:{i:02d}", open=10.0, high=10.1, low=9.9, close=10.05, volume=1000.0, amount=10050.0)
        for i in range(5)
    ]
    fe.seed_multiday_bars("000001", yday_bars, trade_date="2026-12-25", preserve_today_if_missing=False)
    buf = fe._buffers["000001"]
    assert buf.trade_date == "2026-12-25"
    assert len(buf.today_bars) == 0
    assert buf.cum_bar_vol == 0.0
    assert len(buf.hist_bars) == 5


def test_catcher_alignment_dpm_npz_persistence_and_minute_fallback_path_import(tmp_path, monkeypatch):
    """验证 Path 顶层导入修复、H5 滞后自动分钟缓存补齐、stale 禁落盘与跨日全状态清零保留 ledger。"""
    from pathlib import Path
    import ats.fusion.catcher_alignment as ca_mod
    from ats.fusion.catcher_alignment import CatcherAlignmentEngine, CatcherMultiDayLedger
    from ats.fusion.daily_position_matrix import DailyHistoryCube
    from ats.fusion.tide_exhaustion_sprint import ExhaustionMatrix
    from ats.fusion.tide_main_uptrend import MainUptrendMatrix

    # 1. Path 必须已在模块顶层导入，防止 NameError 被静默吞掉
    assert hasattr(ca_mod, "Path") and ca_mod.Path is Path

    # 2. prepare_trading_day 单调推进时清零昨日潮汐瞬态与退避，同时保留 ledger 跨日账本
    eng = CatcherAlignmentEngine(ledger=CatcherMultiDayLedger())
    eng.tide_day = "2026-12-29"
    eng.tide_ts = 100.0
    eng.tide_stocks = {"000001": {"price": 10.0}}
    eng.tide_sectors = {"科技": {"follow_strength": 80.0}}
    eng.tide_top_sectors = [{"sector": "科技"}]
    eng.rotation_tracker._prev_top_sectors = ["科技"]
    eng._v3_day = "2026-12-29"
    eng._v3_dpm_retry_after = 999999.0
    eng._exhaustion_retry_after = 999999.0
    eng._main_uptrend_retry_after = 999999.0
    eng.ledger.upsert_observation(
        code="000001", name="平安银行", day="2026-12-29", ts=100.0,
        price=10.0, sector="银行", sector_follow_strength=70.0, gradient=3,
        gradient_label="G3 共振确认", strong_keep=True,
        sources=("tide",), day_pct=3.5,
    )
    assert eng.prepare_trading_day("2026-12-30") is True
    assert eng.tide_day == ""
    assert eng.tide_stocks == {}
    assert eng.tide_sectors == {}
    assert eng.tide_top_sectors == []
    assert eng.rotation_tracker._prev_top_sectors == []
    assert eng._v3_dpm_retry_after == 0.0
    assert eng._exhaustion_retry_after == 0.0
    assert eng._main_uptrend_retry_after == 0.0
    assert eng.ledger.get("000001") is not None

    # 3. Stale cube（最后日期早于 exp_prev）绝不落盘 exhaustion/main_uptrend npz 且标记 stale + 退避
    codes = ("000001", "000002")
    dates_stale = ["2026-12-25", "2026-12-28"]
    n_t, n_c = len(dates_stale), len(codes)
    arr_px = np.full((n_t, n_c), 10.0, dtype=np.float32)
    arr_vol = np.full((n_t, n_c), 1000.0, dtype=np.float64)
    stale_cube = DailyHistoryCube(
        dates=list(dates_stale), codes=codes,
        open_m=arr_px.copy(), high_m=arr_px.copy() * 1.02,
        low_m=arr_px.copy() * 0.98, close_m=arr_px.copy(),
        vol_m=arr_vol.copy(), amount_m=arr_vol * 10.0, source="test_stale",
    )
    monkeypatch.setattr(eng, "_expected_prev_trade_day", lambda _d: "2026-12-29")
    exh_npz = tmp_path / "exhaustion_matrix_2026-12-30.npz"
    mu_npz = tmp_path / "main_uptrend_matrix_2026-12-30.npz"
    eng._try_build_exhaustion_from_cube("2026-12-30", stale_cube, npz_path_override=exh_npz)
    eng._try_build_main_uptrend_from_cube("2026-12-30", stale_cube, npz_path_override=mu_npz)
    assert not exh_npz.exists()
    assert not mu_npz.exists()
    assert eng._exhaustion_is_stale is True
    assert eng._main_uptrend_is_stale is True

    # 4. 非 stale cube 正常落盘并清除 stale 标记
    dates_ok = ["2026-12-25", "2026-12-28", "2026-12-29"]
    n_t2 = len(dates_ok)
    arr_px2 = np.full((n_t2, n_c), 10.0, dtype=np.float32)
    arr_vol2 = np.full((n_t2, n_c), 1000.0, dtype=np.float64)
    ok_cube = DailyHistoryCube(
        dates=list(dates_ok), codes=codes,
        open_m=arr_px2.copy(), high_m=arr_px2.copy() * 1.02,
        low_m=arr_px2.copy() * 0.98, close_m=arr_px2.copy(),
        vol_m=arr_vol2.copy(), amount_m=arr_vol2 * 10.0, source="test_ok",
    )
    eng._try_build_exhaustion_from_cube("2026-12-30", ok_cube, npz_path_override=exh_npz)
    eng._try_build_main_uptrend_from_cube("2026-12-30", ok_cube, npz_path_override=mu_npz)
    assert exh_npz.is_file()
    assert mu_npz.is_file()
    assert eng._exhaustion_is_stale is False
    assert eng._main_uptrend_is_stale is False
    assert ExhaustionMatrix.load_npz(exh_npz).source_last_date == "2026-12-29"
    assert MainUptrendMatrix.load_npz(mu_npz).source_last_date == "2026-12-29"

