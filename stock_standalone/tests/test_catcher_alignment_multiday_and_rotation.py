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
