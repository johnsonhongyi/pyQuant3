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
