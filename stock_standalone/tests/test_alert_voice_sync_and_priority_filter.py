# -*- coding: utf-8 -*-
import os
import sys
import time
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt6.QtWidgets import QApplication

from ats.alert_notifier import AlertNotifier
from ats.fusion.catcher_alignment import CatcherAlignmentEngine, CatcherMultiDayLedger
from ats.fusion.catcher_broadcaster import CatcherBroadcaster


@pytest.fixture
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def reset_notifier(qapp):
    n = AlertNotifier.get_instance()
    n.clear_queue()
    n._observer_alert_state.clear()
    n._stock_alert_state.clear()
    n._queue_callback_scheduled = False
    yield
    n.clear_queue()
    n._observer_alert_state.clear()
    n._stock_alert_state.clear()
    n._queue_callback_scheduled = False


def test_alert_notifier_voice_toast_sync_and_priority_mapping(qapp):
    """验证普通/潮汐有声信号必须等待语音完成回执后才切换下一条，且按等级分配语音优先级。"""
    notifier = AlertNotifier.get_instance()
    notifier.clear_queue()

    spoken_calls = []

    def fake_speak(text, key=None, on_finished=None, priority=2, deadline=None):
        spoken_calls.append({
            "text": text,
            "key": key,
            "on_finished": on_finished,
            "priority": priority,
            "deadline": deadline,
        })

    item_low = {
        "type": "signal", "code": "600001", "name": "邯郸钢铁",
        "reason": "强度热榜持续播报，邯郸钢铁(600001) G2", "score": 80.0,
        "win_rate": "80%", "parent": None, "source": "潮汐捕手",
        "ts": time.time(), "alert_only": True, "silent": False,
    }
    item_p1 = {
        "type": "signal", "code": "002281", "name": "光迅科技",
        "reason": "退潮破位警报，光迅科技(002281)跌破均线-3.5%", "score": 93.0,
        "win_rate": "破位退潮", "parent": None, "source": "潮汐退潮预警",
        "ts": time.time() + 0.1, "alert_only": True, "silent": False,
    }

    notifier._enqueue_notification_item(item_low)
    notifier._enqueue_notification_item(item_p1)

    # P1 紧急退潮破位应当自动插队排在低优轮播之前
    assert len(notifier._notify_queue) == 2
    assert notifier._notify_queue[0]["code"] == "002281"
    assert notifier._notify_queue[1]["code"] == "600001"

    with patch.object(notifier, "_speak_text", side_effect=fake_speak), \
         patch.object(notifier, "is_toast_enabled", return_value=False), \
         patch.object(notifier, "is_voice_enabled", return_value=True):
        notifier._process_queue()
        assert notifier._is_busy is True
        assert notifier._current_item["code"] == "002281"
        assert len(spoken_calls) == 1
        assert spoken_calls[0]["priority"] == 1  # P1 风险警报，不再硬编码 0
        assert callable(spoken_calls[0]["on_finished"])

        # 未触发 on_finished 前再次调用 _process_queue，绝不能抢跑切到第 2 条
        notifier._process_queue()
        assert notifier._current_item["code"] == "002281"
        assert len(spoken_calls) == 1

        # 模拟第 1 条语音播报完成 -> 触发回执，释放第 1 条，随后处理第 2 条
        spoken_calls[0]["on_finished"]()
        qapp.processEvents()
        assert notifier._is_busy is False

        notifier._process_queue()
        assert notifier._is_busy is True
        assert notifier._current_item["code"] == "600001"
        assert len(spoken_calls) == 2
        assert spoken_calls[1]["priority"] == 3  # 低优观察信号，优先级=3


def test_alert_notifier_queue_cap_eviction_and_priority_order(qapp):
    """验证队列上限保护、高优抢占淘汰低优，以及同股升级替换。"""
    notifier = AlertNotifier.get_instance()
    notifier.clear_queue()

    # 1. 塞入 12 条不同股票的低优观察信号，队列上限应严格控制在 8
    with patch.object(notifier, "_schedule_queue_processing"):
        for i in range(12):
            code = f"6001{i:02d}"
            notifier._enqueue_notification_item({
                "type": "signal",
                "code": code,
                "name": f"测试{i}",
                "reason": f"强度热榜持续播报，测试{i} G2",
                "score": 80.0 + (i % 3),
                "win_rate": "80%",
                "parent": None,
                "source": "潮汐捕手",
                "ts": time.time() + i * 0.01,
                "alert_only": True,
                "silent": True,
            })
        assert len(notifier._notify_queue) == notifier._MAX_NOTIFY_QUEUE_SIZE

        # 2. 同股同级/更低分重复入队应被去重跳过
        res_dup = notifier._enqueue_notification_item({
            "type": "signal",
            "code": notifier._notify_queue[0]["code"],
            "name": "重复测试",
            "reason": "强度热榜持续播报，重复文本",
            "score": 79.0,
            "win_rate": "80%",
            "parent": None,
            "source": "潮汐捕手",
            "ts": time.time() + 1.0,
            "alert_only": True,
            "silent": True,
        })
        assert res_dup is False

        # 3. 高优先级风险警报到来时，队列满依然能挤掉最低优项并排在队首
        res_hi = notifier._enqueue_notification_item({
            "type": "signal",
            "code": "300394",
            "name": "天孚通信",
            "reason": "退潮破位警报，天孚通信(300394)跌破均线-4.0%",
            "score": 95.0,
            "win_rate": "破位退潮",
            "parent": None,
            "source": "潮汐退潮预警",
            "ts": time.time() + 2.0,
            "alert_only": True,
            "silent": True,
        })
        assert res_hi is True
        assert len(notifier._notify_queue) == notifier._MAX_NOTIFY_QUEUE_SIZE
        assert notifier._notify_queue[0]["code"] == "300394"


def test_catcher_broadcaster_batch_topk_suppression_and_throttle(tmp_path):
    """验证 CatcherBroadcaster 批内优先级筛选、Top-2 截断、同板块退潮去重与跨批节流。"""
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "bc_filter.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    captured = []

    class _FakeNotifier:
        _notify_queue = ()
        _is_busy = False

        def notify_special_signal(self, **kwargs):
            captured.append(kwargs)
            return True

    bc = CatcherBroadcaster(notifier_provider=lambda: _FakeNotifier(), bypass_session_check=True)
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))

    transitions = []
    # 制造 5 只 FIRST_CATCH (2 只 G2, 2 只 G3, 1 只 G4)
    specs = [
        ("000001", "低梯一", 2, "G2 板块跟强", 60.0),
        ("000002", "低梯二", 2, "G2 板块跟强", 62.0),
        ("000003", "中梯一", 3, "G3 共振确认", 75.0),
        ("000004", "中梯二", 3, "G3 共振确认", 78.0),
        ("000005", "主升龙", 4, "G4 主升领涨", 88.0),
    ]
    for code, name, grad, glbl, fs in specs:
        _, tr = ledger.upsert_observation(
            code=code, name=name, day=day, ts=now,
            price=20.0, day_pct=6.5, sector="算力", sector_follow_strength=fs,
            sources=["tide", "hot_pool"] if grad >= 3 else ["tide"],
            gradient=grad, gradient_label=glbl, strong_keep=True,
        )
        transitions.append(tr)

    # 再加 1 只仅仅 new_sources_added 但梯度仍为 G2 的标的 -> 不应触发 GRADIENT_UPGRADE
    ledger.upsert_observation(
        code="000006", name="伪升级", day=day, ts=now - 10,
        price=15.0, day_pct=3.0, sector="算力", sector_follow_strength=70.0,
        sources=["tide"], gradient=2, gradient_label="G2 板块跟强", strong_keep=True,
    )
    _, tr_fake_upg = ledger.upsert_observation(
        code="000006", name="伪升级", day=day, ts=now,
        price=15.1, day_pct=3.2, sector="算力", sector_follow_strength=70.0,
        sources=["tide", "hot_pool"], gradient=2, gradient_label="G2 板块跟强", strong_keep=True,
    )
    transitions.append(tr_fake_upg)

    # 同一板块群体退潮 + 同板块个股退潮破位 -> 个股应被群体退潮去重抑制
    ebbs = [
        {
            "kind": "GROUP_EBB_WARN", "group_key": "CPO", "sector": "CPO",
            "count": 3, "names_cn": "天孚、新易盛", "avg_vwap_bias": -2.5, "code": "300394",
        },
        {
            "kind": "EBB_BREAK_WARN", "code": "300502", "name": "新易盛", "sector": "CPO",
            "day": day, "ts": now, "vwap_bias": -3.1, "day_pct": -4.0, "ebb_reason": "破均线",
        },
    ]

    sent = bc.process_updates([], transitions, eng, ebb_events=ebbs, now=now)
    kinds = [s["kind"] for s in sent]
    # 1) GROUP_EBB_WARN 触发，同板块 EBB_BREAK_WARN 被抑制
    assert "GROUP_EBB_WARN" in kinds
    assert "EBB_BREAK_WARN" not in kinds
    # 2) 非 Tier 0 最多只发 2 条，且优先挑出 G4("000005") 和 G3("000004")
    non_p0_codes = [s["code"] for s in sent if s["kind"] != "GROUP_EBB_WARN"]
    assert len(non_p0_codes) == 2
    assert non_p0_codes == ["000005", "000004"]

    # 3) 3 秒后再次触发普通信号，受跨批全局节流控制应被抑制；且队列非空/刚播报时热榜轮播不插嘴
    _, tr_next = ledger.upsert_observation(
        code="000007", name="后排股", day=day, ts=now + 3,
        price=10.0, day_pct=4.0, sector="算力", sector_follow_strength=72.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    sent2 = bc.process_updates([], [tr_next], eng, now=now + 3.0)
    assert sent2 == []

    rot = bc.tick_hot_rank_broadcast(eng, now=now + 10.0)
    assert rot is None


def test_orphan_timer_token_guard_and_group_vs_stock_dedup(qapp):
    """验证孤儿定时器 token 校验防误杀新弹窗，以及群体/板块 P0 警报与单股信号互不误杀。"""
    notifier = AlertNotifier.get_instance()
    notifier.clear_queue()

    # 1) 单股破位 (93分) 后 10s 同领涨股触发群体退潮 (95分) 及不同板块 000001 兜底警报均不得被拦截
    with patch.object(notifier, "_schedule_queue_processing"):
        assert notifier._enqueue_notification_item({
            "type": "signal", "code": "300394", "name": "天孚通信",
            "reason": "退潮破位警报，天孚通信(300394)跌破均线-3.2%", "score": 93.0,
            "win_rate": "破位退潮", "parent": None, "source": "潮汐退潮预警",
            "ts": time.time(), "alert_only": True, "silent": True,
        }) is True
        assert notifier._enqueue_notification_item({
            "type": "signal", "code": "300394", "name": "群体退潮·CPO",
            "reason": "主线群体退潮警报，CPO等3只关注强股同步破均转弱", "score": 95.0,
            "win_rate": "群体退潮", "parent": None, "source": "潮汐退潮预警",
            "ts": time.time() + 1.0, "alert_only": True, "silent": True,
        }) is True
        assert notifier._enqueue_notification_item({
            "type": "signal", "code": "000001", "name": "主线退潮·算力",
            "reason": "主线退潮警报，算力板块强度骤降", "score": 96.0,
            "win_rate": "主线退潮", "parent": None, "source": "潮汐板块轮转",
            "ts": time.time() + 2.0, "alert_only": True, "silent": True,
        }) is True
        assert notifier._enqueue_notification_item({
            "type": "signal", "code": "000001", "name": "主线退潮·机器人",
            "reason": "主线退潮警报，机器人板块强度骤降", "score": 96.0,
            "win_rate": "主线退潮", "parent": None, "source": "潮汐板块轮转",
            "ts": time.time() + 3.0, "alert_only": True, "silent": True,
        }) is True
        assert len(notifier._notify_queue) == 4

    # 2) 旧条目 token 到期回调不得误杀新条目
    notifier.clear_queue()
    with patch.object(notifier, "_speak_text"), \
         patch.object(notifier, "is_toast_enabled", return_value=False), \
         patch.object(notifier, "is_voice_enabled", return_value=True):
        notifier._enqueue_notification_item({
            "type": "signal", "code": "600519", "name": "贵州茅台",
            "reason": "退潮破位警报，贵州茅台(600519)", "score": 93.0,
            "win_rate": "破位退潮", "parent": None, "source": "潮汐退潮预警",
            "ts": time.time(), "alert_only": True, "silent": False,
        })
        notifier._process_queue()
        cur_tok = notifier._active_item_token
        assert cur_tok is not None
        assert notifier._is_busy is True
        notifier._on_current_item_finished(token=cur_tok - 1)  # 旧孤儿定时器
        assert notifier._is_busy is True
        assert notifier._active_item_token == cur_tok
        notifier._on_current_item_finished(token=cur_tok)      # 合法当前 token
        assert notifier._is_busy is False


def test_priority_rank_fixes_g4_rotation_and_trade_directive():
    """验证 G4 轮播/去弱淘汰保持低优 P4，集中交易指令获得 P1。"""
    n = AlertNotifier.get_instance()
    assert n._compute_priority_rank({
        "type": "signal", "code": "000001", "source": "多日捕手", "score": 86.0, "alert_only": True,
        "reason": "每日强度跟踪第3日，盛科通信(688702)，G4 主升领涨",
    }) == 4
    assert n._compute_priority_rank({
        "type": "signal", "code": "000001", "source": "多日捕手", "score": 86.0, "alert_only": True,
        "reason": "去弱淘汰预警，盛科通信(688702)由G4 主升领涨转弱跌出留强池",
    }) == 4
    assert n._compute_priority_rank({
        "type": "signal", "code": "000001", "source": "集中交易", "score": 88.0, "alert_only": False,
        "reason": "【集中买入指令】回踩支撑位建仓",
    }) == 1


def test_catcher_broadcaster_frame2_group_suppression_and_break_outranks_g4(tmp_path):
    """验证第 2 帧群体退潮持续抑制成员个股、破位警报优先级高于 G4 买点且 P0 不被 q_len>=6 拒收。"""
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "bc_f2.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)
    captured = []

    class _BusyFakeNotifier:
        _notify_queue = [1, 2, 3, 4, 5, 6]  # 队列已达 6
        _is_busy = True

        def notify_special_signal(self, **kwargs):
            captured.append(kwargs)
            return True

    bc = CatcherBroadcaster(notifier_provider=lambda: _BusyFakeNotifier(), bypass_session_check=True)
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))

    # 帧 1：WATCH 群体退潮 (sector="重点关注主线", codes=["300394", "300502"]) 应穿透 q_len>=6 发出
    ebbs_f1 = [
        {
            "kind": "GROUP_EBB_WARN", "group_key": "WATCH", "sector": "重点关注主线",
            "codes": ["300394", "300502"], "count": 2, "names_cn": "天孚、新易盛",
            "avg_vwap_bias": -2.5, "code": "300394",
        },
        {
            "kind": "EBB_BREAK_WARN", "code": "300502", "name": "新易盛", "sector": "CPO",
            "day": day, "ts": now, "vwap_bias": -3.1, "day_pct": -4.0, "ebb_reason": "破均线",
        },
    ]
    sent1 = bc.process_updates([], [], eng, ebb_events=ebbs_f1, now=now)
    assert [s["kind"] for s in sent1] == ["GROUP_EBB_WARN"]

    # 帧 2（5 秒后）：GROUP_EBB_WARN 命中 600s 冷却，但同成员 300502 依然必须被持续抑制
    ebbs_f2 = [
        ebbs_f1[0],
        dict(ebbs_f1[1], ts=now + 5.0),
    ]
    sent2 = bc.process_updates([], [], eng, ebb_events=ebbs_f2, now=now + 5.0)
    assert sent2 == []

    # 独立未入账本自选股 EBB_BREAK_WARN (e_grad=0) 与 2 只 G4 FIRST_CATCH 同批 -> 破位警报必须优先入选 Top-2
    tr_list = []
    for code, name in (("000010", "G4甲"), ("000011", "G4乙")):
        _, tr = ledger.upsert_observation(
            code=code, name=name, day=day, ts=now + 30.0,
            price=20.0, day_pct=8.0, sector="AI", sector_follow_strength=90.0,
            sources=["tide", "hot_pool"], gradient=4, gradient_label="G4 主升领涨", strong_keep=True,
        )
        tr_list.append(tr)
    ebbs_f3 = [{
        "kind": "EBB_BREAK_WARN", "code": "688702", "name": "盛科通信", "sector": "半导体",
        "day": day, "ts": now + 30.0, "vwap_bias": -3.5, "day_pct": -2.0, "ebb_reason": "破均线",
    }]
    sent3 = bc.process_updates([], tr_list, eng, ebb_events=ebbs_f3, now=now + 30.0)
    assert len(sent3) == 2
    assert sent3[0]["kind"] == "EBB_BREAK_WARN"
    assert sent3[0]["code"] == "688702"


def test_alert_manager_speak_invokes_receipt_when_disabled():
    """验证底层 AlertManager 静音时 speak(..., receipt=...) 立即回执 CANCELLED，不再导致前端卡等 18s。"""
    import types
    from alert_manager import AlertManager

    dummy = types.SimpleNamespace(enabled=True, voice_enabled=False)
    receipts = []
    AlertManager.speak(
        dummy,
        "测试文本",
        priority=1,
        key="000001",
        deadline=time.time() + 10.0,
        receipt=lambda st, now, dl, rsn: receipts.append((st, rsn)),
    )
    assert receipts == [("CANCELLED", "voice_disabled")]


def test_fusion_ladder_consumes_throttled_alert_without_zombie_retry(monkeypatch):
    """验证梯度热榜被 AlertNotifier 限流/冷却拒收后直接标记 seen 避免过期复燃，而真实禁用仍保持重试。"""
    import types
    import ats.ui.fusion_ladder_dialog as ui
    import ats.alert_notifier as notifier_module
    from ats.fusion.hot_pool_alerts import reset_hot_pool_ui_claims_for_testing

    reset_hot_pool_ui_claims_for_testing()
    day = "2026-12-11"
    now_ts = time.time()
    monkeypatch.setattr(ui, "today_str", lambda: day)
    monkeypatch.setattr(ui, "name_of", lambda code: "测试股")
    monkeypatch.setattr(ui, "is_hot_pool_notification_enabled", lambda: True)

    class _ThrottledNotifier:
        _last_reject_reason = "throttled"

        def notify_special_signal(self, **kwargs):
            return False

    monkeypatch.setattr(notifier_module, "get_alert_notifier", lambda: _ThrottledNotifier())
    state = types.SimpleNamespace(alerts_log=[
        dict(trade_date=day, code="000001", transition="FIRST_OBSERVED_TREND",
             pulse_id="p1", ts=now_ts, reason="10v_structure_reclaim", watch_score=80.0),
    ])
    dialog = types.SimpleNamespace(
        _hot_pool_initialized=True,
        _enable_cross_process_toast=True,
        _hot_pool_notification_started_ts=now_ts - 10.0,
    )
    ui.FusionLadderDialog._consume_hot_pool_alerts(dialog, state, False, day)
    assert len(dialog._seen_hot_pool_alert_keys) == 1


def test_zombie_ebb_filtered_and_broadcaster_pending_buy_recovery(tmp_path):
    """验证历史 G0/G1 僵尸股不发 EBB_BREAK_WARN，且被 15s 节流/满批暂缓的 G3/G4 买点通过 pending 缓冲自动补发。"""
    from ats.fusion.catcher_alignment import _is_ebb_broadcast_eligible, TrackedCatchItem

    day = "2026-12-23"
    zombie = TrackedCatchItem(
        code="000001", name="僵尸股", first_catch_date="2026-12-08",
        first_catch_ts=1.0, first_catch_price=10.0, first_catch_source="tide",
        first_catch_sector="旧题材", last_seen_date="2026-12-22", last_seen_ts=2.0,
        last_seen_price=9.0, gradient=1, strong_keep=False,
        daily_history={"2026-12-08": {"gradient": 3}, "2026-12-22": {"gradient": 1}},
    )
    fresh_drop = TrackedCatchItem(
        code="000002", name="昨日强股", first_catch_date="2026-12-20",
        first_catch_ts=1.0, first_catch_price=10.0, first_catch_source="tide",
        first_catch_sector="主线", last_seen_date="2026-12-22", last_seen_ts=2.0,
        last_seen_price=11.0, gradient=1, strong_keep=False,
        daily_history={"2026-12-22": {"gradient": 3}},
    )
    assert _is_ebb_broadcast_eligible(zombie, day, is_watched=False) is False
    assert _is_ebb_broadcast_eligible(zombie, day, is_watched=True) is True
    assert _is_ebb_broadcast_eligible(fresh_drop, day, is_watched=False) is True

    # Broadcaster: 2 条 EBB_BREAK_WARN 与 1 条 G3 FIRST_CATCH 同批 -> 单批最多 1 条 EBB，保证买点不被饿死
    ledger = CatcherMultiDayLedger(ledger_path=str(tmp_path / "bc_pending.json"), persist_enabled=True)
    eng = CatcherAlignmentEngine(ledger=ledger)

    class _FakeNotifier:
        _notify_queue = ()
        _is_busy = False

        def notify_special_signal(self, **kwargs):
            return True

    bc = CatcherBroadcaster(notifier_provider=lambda: _FakeNotifier(), bypass_session_check=True)
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    _, tr_buy = ledger.upsert_observation(
        code="300502", name="新易盛", day=today, ts=now,
        price=100.0, day_pct=5.2, sector="CPO", sector_follow_strength=80.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    ebbs = [
        {"kind": "EBB_BREAK_WARN", "code": "600001", "name": "破位甲", "sector": "A", "day": today, "ts": now, "vwap_bias": -3.0, "day_pct": -4.0},
        {"kind": "EBB_BREAK_WARN", "code": "600002", "name": "破位乙", "sector": "B", "day": today, "ts": now, "vwap_bias": -3.5, "day_pct": -5.0},
    ]
    sent1 = bc.process_updates([], [tr_buy], eng, ebb_events=ebbs, now=now)
    assert [s["kind"] for s in sent1] == ["EBB_BREAK_WARN", "FIRST_CATCH"]
    assert sent1[1]["code"] == "300502"
    assert "【可操作窗口】" in sent1[1]["reason"]

    # 3 秒后新 G3 买点因 15s 节流被暂缓至 pending，16 秒后自动补发（无需再次传入 transition）
    _, tr_delay = ledger.upsert_observation(
        code="300394", name="天孚通信", day=today, ts=now + 3.0,
        price=80.0, day_pct=4.5, sector="CPO", sector_follow_strength=82.0,
        sources=["tide", "hot_pool"], gradient=3, gradient_label="G3 共振确认", strong_keep=True,
    )
    assert bc.process_updates([], [tr_delay], eng, now=now + 3.0) == []
    assert bc.get_telemetry()["pending_buy_candidates"] == 1
    sent_recov = bc.process_updates([], [], eng, now=now + 16.0)
    assert len(sent_recov) == 1 and sent_recov[0]["code"] == "300394"
    assert bc.get_telemetry()["pending_buy_candidates"] == 0


def test_notify_special_signal_no_state_pollution_on_overflow_and_observer_group_isolation(qapp):
    """验证业务信号队列满拒收时不污染全天去重/冷却，且观察层 ACTION_SIGNAL 与 EBB_RISK 互不封杀。"""
    from ats.signal_ledger import get_signal_ledger

    notifier = AlertNotifier.get_instance()
    notifier.clear_queue()
    notifier._stock_alert_state.clear()
    notifier._observer_alert_state.clear()
    ledger = get_signal_ledger()
    orig_keys = set(getattr(ledger, "_notified_keys", set()))

    try:
        # 1) 队列已满（8条高优业务信号），新普通业务信号应被 overflow 拒收且不写入 _stock_alert_state 或 SignalLedger
        with patch.object(notifier, "_schedule_queue_processing"):
            for i in range(8):
                notifier._enqueue_notification_item({
                    "type": "signal", "code": f"6008{i:02d}", "name": f"占位{i}",
                    "reason": "双加速点火", "score": 96.0, "win_rate": "90%",
                    "parent": None, "source": "测试", "ts": time.time() + i * 0.01,
                    "alert_only": False, "silent": True,
                })
            res = notifier.notify_special_signal(
                code="300999", name="被挤股", reason="满队测试信号",
                score=85.0, is_force=False, source="龙头突击", alert_only=False, silent=True,
            )
            assert res is False
            assert "300999" not in notifier._stock_alert_state
            assert not ledger.is_notified_today("300999", "满队测试信号")

        # 2) 观察层：同股先发买点 (ACTION_SIGNAL)，紧接着发退潮破位 (EBB_RISK) 必须放行不互杀
        notifier.clear_queue()
        with patch.object(notifier, "_schedule_queue_processing"), \
             patch.dict(os.environ, {}, clear=False):
            r_buy = notifier.notify_special_signal(
                code="002281", name="光迅科技", reason="第一时间挖掘，光迅科技晋级三级共振",
                score=87.0, is_force=True, source="潮汐捕手", alert_only=True, silent=True,
            )
            assert r_buy is True
            g_buy = notifier._observer_channel_group({"source": "潮汐捕手", "reason": "第一时间挖掘"})
            g_ebb = notifier._observer_channel_group({"source": "潮汐退潮预警", "reason": "退潮破位警报"})
            g_rot = notifier._observer_channel_group({"source": "多日捕手", "reason": "每日强度跟踪第2日"})
            assert len({g_buy, g_ebb, g_rot}) == 3
    finally:
        ledger._notified_keys = orig_keys


def test_tide_alert_poller_does_not_mute_on_queued_and_recovers_on_cancelled(tmp_path, monkeypatch):
    """验证 TideAlertPoller 两阶段延迟协议：QUEUED 暂缓、START 静音、CANCELLED 补发、超时救援。"""
    import json
    from ats.fusion import tide_alerts as ta

    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    monkeypatch.setattr(ta, "in_trading_session", lambda _now=None: True)
    monkeypatch.setattr(ta, "today_str", lambda _now=None: day)

    voice_file = tmp_path / f"spool_tk_tide_voice_{day}.jsonl"
    sig_file = tmp_path / f"spool_tk_v3_shadow_{day}.jsonl"

    ev_queued_only = "v3:ev_queued"
    ev_cancelled = "v3:ev_cancelled"
    ev_started = "v3:ev_started"
    ev_chasing = "v3:ev_chasing"

    voice_rows = [
        {"source": "tide_voice", "priority_tier": "VOICE_RECEIPT", "signal_kind": "QUEUED", "detail": {"signal_event_id": ev_queued_only}},
        {"source": "tide_voice", "priority_tier": "VOICE_RECEIPT", "signal_kind": "QUEUED", "detail": {"signal_event_id": ev_cancelled}},
        {"source": "tide_voice", "priority_tier": "VOICE_RECEIPT", "signal_kind": "CANCELLED", "detail": {"signal_event_id": ev_cancelled, "reason": "queue_evicted"}},
        {"source": "tide_voice", "priority_tier": "VOICE_RECEIPT", "signal_kind": "START", "detail": {"signal_event_id": ev_started}},
    ]
    voice_file.write_text("\n".join(json.dumps(r) for r in voice_rows) + "\n", encoding="utf-8")

    sig_rows = [
        {"event_id": ev_queued_only, "trade_date": day, "ts": now - 2, "code": "000001", "signal_kind": "V3_SHADOW_SHADOW_ENTRY", "detail": {"pct": 2.1}},
        {"event_id": ev_cancelled, "trade_date": day, "ts": now - 2, "code": "000002", "signal_kind": "V3_SHADOW_SHADOW_ENTRY", "detail": {"pct": 1.8}},
        {"event_id": ev_started, "trade_date": day, "ts": now - 2, "code": "000003", "signal_kind": "V3_SHADOW_SHADOW_ENTRY", "detail": {"pct": 2.0}},
        {"event_id": ev_chasing, "trade_date": day, "ts": now - 2, "code": "000004", "signal_kind": "V3_SHADOW_SHADOW_ENTRY", "detail": {"pct": 7.5}},
    ]
    sig_file.write_text("\n".join(json.dumps(r) for r in sig_rows) + "\n", encoding="utf-8")

    received = {}
    poller = ta.TideAlertPoller(lambda rec, silent=False: received.__setitem__(rec["event_id"], silent), spool_dir=str(tmp_path))
    # 首轮 age=2s：ev_queued_only 应暂缓等待，其余 3 条即时处理
    assert poller.poll(now=now) == 3
    assert ev_queued_only not in received
    assert received[ev_cancelled] is False     # CANCELLED 立即恢复 ATS 发声
    assert received[ev_started] is True        # START 已真正开播才静音
    assert received[ev_chasing] is True        # 追高 >=6% 静默观察

    # 5 秒后（age=7s >= 6s）：ev_queued_only 仍停留在 QUEUED 未 START，ATS 超时救援补发
    assert poller.poll(now=now + 5.0) == 1
    assert received[ev_queued_only] is False


def test_hot_pool_alert_poller_filters_positive_ev_subtypes(tmp_path, monkeypatch):
    """验证 HotPoolAlertPoller 仅放行实证正期望 P1_ACTION 子类，屏蔽 REARMED 与追高 FIRST_OBSERVED_TREND。"""
    import json
    from ats.fusion import hot_pool_alerts as hpa

    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    monkeypatch.setattr(hpa, "in_trading_session", lambda _now=None: True)
    monkeypatch.setattr(hpa, "today_str", lambda _now=None: day)

    sp_file = tmp_path / f"spool_ats_{day}.jsonl"
    rows = [
        {"trade_date": day, "ts": now - 2, "source": "hot_pool", "priority_tier": "P1_ACTION", "signal_kind": "PROMOTED_TO_CORE_LEADER", "code": "000001", "detail": {"pct": 3.5}},
        {"trade_date": day, "ts": now - 2, "source": "hot_pool", "priority_tier": "P1_ACTION", "signal_kind": "FIRST_OBSERVED_BOTTOM", "code": "000002", "detail": {"pct": 1.0}},
        {"trade_date": day, "ts": now - 2, "source": "hot_pool", "priority_tier": "P1_ACTION", "signal_kind": "REARMED", "code": "000003", "detail": {"pct": 2.0}},
        {"trade_date": day, "ts": now - 2, "source": "hot_pool", "priority_tier": "P1_ACTION", "signal_kind": "FIRST_OBSERVED_TREND", "code": "000004", "detail": {"pct": 2.5}},
        {"trade_date": day, "ts": now - 2, "source": "hot_pool", "priority_tier": "P1_ACTION", "signal_kind": "FIRST_OBSERVED_TREND", "code": "000005", "detail": {"pct": -1.2}},
        {"trade_date": day, "ts": now - 2, "source": "hot_pool", "priority_tier": "P1_ACTION", "signal_kind": "OPEN_LOW_VWAP_CONFIRMED", "code": "000006", "detail": {"pct": 6.2}},
        {"trade_date": day, "ts": now - 2, "source": "hot_pool", "priority_tier": "P1_ACTION", "signal_kind": "OPEN_LOW_VWAP_CONFIRMED", "code": "000007", "detail": {"pct": 2.8}},
    ]
    sp_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    picked = []
    poller = hpa.HotPoolAlertPoller(lambda rec: picked.append((rec["code"], rec["signal_kind"])), spool_dir=str(tmp_path))
    assert poller.poll(now=now) == 4
    assert picked == [
        ("000001", "PROMOTED_TO_CORE_LEADER"),
        ("000002", "FIRST_OBSERVED_BOTTOM"),
        ("000005", "FIRST_OBSERVED_TREND"),
        ("000007", "OPEN_LOW_VWAP_CONFIRMED"),
    ]


def test_signal_dashboard_banner_uses_valid_send_alert_not_force_or_p0():
    """验证 signal_dashboard_panel._show_alert_banner 移除非法 force=True 与默认 priority=0。"""
    import types
    from signal_dashboard_panel import SignalDashboardPanel

    calls = []

    class _DummyMgr:
        def send_alert(self, message, priority=2, key=None, cooldown=0):
            calls.append((message, priority, key, cooldown))

    panel = types.SimpleNamespace(
        alert_banner=types.SimpleNamespace(setText=lambda _t: None, setVisible=lambda _v: None),
        _banner_timer=types.SimpleNamespace(start=lambda _ms: None),
    )
    with patch("signal_dashboard_panel.get_alert_manager", return_value=_DummyMgr()):
        SignalDashboardPanel._show_alert_banner(panel, "600519 破位止损")
        SignalDashboardPanel._show_alert_banner(panel, "600001 常规提示")

    assert len(calls) == 2
    assert calls[0][1] == 1 and calls[0][2] == "600519"
    assert calls[1][1] == 2 and calls[1][2] == "600001"


def test_hot_pool_ui_claim_dedup_pending_ttl_no_renew_and_rearmed_pct_field(tmp_path):
    """验证 HotPool UI 跨窗共享去重、pending 买点 TTL 不无限续期及 REARMED 正确读取 st.pct。"""
    from ats.fusion.hot_pool_alerts import claim_hot_pool_ui_alert, reset_hot_pool_ui_claims_for_testing
    from ats.fusion.hot_pool import HotPoolState, HotPoolCalibratedConfig, StockSeatState

    reset_hot_pool_ui_claims_for_testing()
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    # 1) 共享 UI claim：首次成功，同 pulse_id 或 TTL 内同 (day, code, transition) 均拒收
    assert claim_hot_pool_ui_alert(day, "000001", "PROMOTED_TO_CORE_LEADER", pulse_id="p1", now=now) is True
    assert claim_hot_pool_ui_alert(day, "000001", "PROMOTED_TO_CORE_LEADER", pulse_id="p1", now=now + 5) is False
    assert claim_hot_pool_ui_alert(day, "000001", "PROMOTED_TO_CORE_LEADER", pulse_id="p2", now=now + 10) is False
    assert claim_hot_pool_ui_alert(day, "000001", "PROMOTED_TO_CORE_LEADER", pulse_id="p2", now=now + 305) is True

    # 2) _stash_pending_buy 保留原始首次暂缓时间戳，绝不无限续期
    bc = CatcherBroadcaster(notifier_provider=lambda: None, bypass_session_check=True)
    bc._stash_pending_buy(("300394", "FIRST_CATCH"), now, {"tier_r": 2, "payload": {"score": 87.0}})
    bc._stash_pending_buy(("300394", "FIRST_CATCH"), now + 120.0, {"tier_r": 2, "payload": {"score": 89.0}})
    assert bc._pending_buy_candidates[("300394", "FIRST_CATCH")][0] == now
    assert bc._pending_buy_candidates[("300394", "FIRST_CATCH")][1]["payload"]["score"] == 89.0

    # 3) HotPoolState._emit_alert 生产配置下 REARMED 正确读取 st.pct（低开 pct<0 不被 empirical_low_ev_rearmed 误杀）
    cfg = HotPoolCalibratedConfig(notify_seat_transitions=False)
    hp = HotPoolState(config=cfg)
    st_low = StockSeatState(code="002281", trade_date=day, seat="TREND_WATCH", pct=-1.5, price=30.0, watch_score=90.0)
    st_hi = StockSeatState(code="002282", trade_date=day, seat="TREND_WATCH", pct=2.5, price=20.0, watch_score=90.0)
    hp._emit_alert(
        "REARMED", st_low, now, "open_low_vwap_confirmed", 30.0, pulse_id="pl1",
        extra_fields={"merged_open_low_vwap": True},
    )
    hp._emit_alert(
        "REARMED", st_hi, now, "open_low_vwap_confirmed", 20.0, pulse_id="pl2",
        extra_fields={"merged_open_low_vwap": True},
    )
    assert len(hp.alerts_log) == 2
    assert hp.alerts_log[0].get("notification_suppressed") != "empirical_low_ev_rearmed"
    assert hp.alerts_log[1].get("notification_suppressed") == "empirical_low_ev_rearmed"
