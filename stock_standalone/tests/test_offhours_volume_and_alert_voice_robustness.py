# -*- coding: utf-8 -*-
"""
专项回归测试：
1. 验证 ATS 底部成交量等信息在非交易时间/休市时能从 current_df 正确提取并刷新状态栏；
2. 验证大盘全市成交额定时播报不受 30 分钟文本指纹防抖误杀，确保定时播报总是成功播报；
3. 验证 _check_market_volume_announcement 仅在成功播报后才消耗令牌，防数据为空时提前作废；
4. 验证 AlertNotifier 队列看门狗超时自愈机制，防止 11 点后或下午语音假死；
5. 验证 AlertNotifier 尊重底层语音开关，开启时委派播报。
"""
import sys
import time
import threading
from types import SimpleNamespace
import pytest
import pandas as pd
from unittest.mock import MagicMock, patch
from PyQt6.QtWidgets import QApplication, QLabel

from ats.capital_dragon_engine import CapitalDragonEngine
from ats.alert_notifier import AlertNotifier
from alert_manager import AlertManager


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_offhours_market_summary_from_current_df(qapp):
    """验证非交易时段当后台 TDX 缓存为空时，能够从 current_df 兜底提取并生成有效成交额 HTML"""
    cde = CapitalDragonEngine.get_instance()
    # 模拟后台缓存为空
    cde._bg_market_summary_cache = None

    # 构建包含四大指数的 mock DataFrame
    data = [
        {"code": "999999", "name": "上证指数", "amount": 672414367744.0, "vol_ratio": 0.85, "price": 3648.3},
        {"code": "399001", "name": "深证成指", "amount": 788543897600.0, "vol_ratio": 0.96, "price": 11245.73},
        {"code": "399006", "name": "创业板指", "amount": 383305646080.0, "vol_ratio": 0.93, "price": 2548.15},
        {"code": "899050", "name": "北证50",   "amount": 12076132352.0,  "vol_ratio": 0.97, "price": 931.64},
    ]
    df_mock = pd.DataFrame(data)

    # 提取大盘摘要
    summary = cde.get_market_indices_and_volume_summary(df_all=df_mock)
    assert summary is not None
    assert summary["total_amt"] > 0
    # 上证 6724.1 + 深证 7885.4 + 北证 120.8 约为 14730 亿
    assert summary["sh_amt"] == pytest.approx(6724.14, rel=1e-2)
    assert summary["sz_amt"] == pytest.approx(7885.44, rel=1e-2)
    assert summary["bj_amt"] == pytest.approx(120.76, rel=1e-2)
    assert summary["cy_amt"] == pytest.approx(3833.06, rel=1e-2)
    assert "formatted_html" in summary
    assert "上证:" in summary["formatted_html"]
    assert "深证:" in summary["formatted_html"]
    assert "创业板:" in summary["formatted_html"]
    assert "北证:" in summary["formatted_html"]
    assert "全市:" in summary["formatted_html"]
    assert "14730" in summary["formatted_html"]


def test_market_volume_alert_exempt_from_fingerprint_debounce():
    """验证大盘全市成交额播报豁免 30 分钟文本结构指纹防抖"""
    mgr = AlertManager()
    mgr.enabled = True
    mgr.voice_enabled = True

    # 构造两条间隔不到 1800 秒但属于不同时刻的成交量播报文本
    msg1 = "全市成交额8500.5亿元，较昨放量500.2亿元，全天预估1.5万亿元。"
    msg2 = "全市成交额10500.8亿元，较昨放量600.5亿元，全天预估1.6万亿元。"

    # 清除历史
    mgr.message_cooldowns.clear()

    # 第一条发送
    with patch.object(mgr, '_do_send_alert') as mock_send:
        mgr.send_alert(msg1, priority=0)
        assert mock_send.called
        assert mock_send.call_args[0][0] == msg1

    # 第二条在紧随其后发送（模拟 30 分钟内再次播报相同结构指纹的成交额）
    with patch.object(mgr, '_do_send_alert') as mock_send2:
        mgr.send_alert(msg2, priority=0)
        # 必须放行，绝对不能被防抖吞掉！
        assert mock_send2.called
        assert mock_send2.call_args[0][0] == msg2


def test_announcement_slot_not_consumed_on_empty_data(qapp):
    """验证成交量定时播报在数据为空时不消耗令牌，数据就绪后才消耗并播报"""
    from ats.ui.main_window import ATSMainWindow
    window = ATSMainWindow.__new__(ATSMainWindow)
    window._announced_market_volume_slots = set()
    window.current_df = None

    import datetime
    now_dt = datetime.datetime.strptime("2026-10-27 10:00:00", "%Y-%m-%d %H:%M:%S")

    # 1. 当数据为空 (total_amt <= 0) 时
    empty_summary = {"total_amt": 0.0, "plain_text": ""}
    with patch.object(CapitalDragonEngine, "get_instance") as mock_cde, \
         patch.object(AlertNotifier, "get_instance") as mock_notifier, \
         patch("JohnsonUtil.commonTips.get_work_day_status", return_value=True):
        
        cde_inst = MagicMock()
        cde_inst.get_market_indices_and_volume_summary.return_value = empty_summary
        mock_cde.return_value = cde_inst
        
        notifier_inst = MagicMock()
        mock_notifier.return_value = notifier_inst

        window._check_market_volume_announcement(now_dt=now_dt)

        # 令牌未被消耗
        assert ("2026-10-27", "10:00") not in window._announced_market_volume_slots
        # 未触发播报
        assert not notifier_inst.notify_market_volume.called

    # 2. 当数据有效 (total_amt > 0) 时
    valid_summary = {"total_amt": 15000.0, "plain_text": "全市成交额1.5万亿"}
    with patch.object(CapitalDragonEngine, "get_instance") as mock_cde, \
         patch.object(AlertNotifier, "get_instance") as mock_notifier, \
         patch("JohnsonUtil.commonTips.get_work_day_status", return_value=True):
        
        cde_inst = MagicMock()
        cde_inst.get_market_indices_and_volume_summary.return_value = valid_summary
        mock_cde.return_value = cde_inst
        
        notifier_inst = MagicMock()
        mock_notifier.return_value = notifier_inst

        window._check_market_volume_announcement(now_dt=now_dt)

        # 令牌成功消耗
        assert ("2026-10-27", "10:00") in window._announced_market_volume_slots
        # 成功触发播报
        assert notifier_inst.notify_market_volume.called


def test_alert_notifier_queue_watchdog():
    """验证 AlertNotifier 队列看门狗在 _is_busy 异常超时时自动强制复位以防卡死"""
    notifier = AlertNotifier.get_instance()
    notifier._is_busy = True
    # 模拟 _is_busy 已卡住了 15 秒
    notifier._busy_start_mono = time.monotonic() - 15.0

    item = {
        "type": "market_volume",
        "title": "测试播报",
        "message": "测试内容",
        "voice_text": "测试语音",
        "parent": None
    }
    notifier._notify_queue.append(item)

    # 触发 _process_queue
    with patch.object(notifier, "_speak_text"):
        notifier._process_queue()

    # 看门狗应自动复位 _is_busy 并重新开始处理 item
    assert notifier._is_busy is True
    assert (time.monotonic() - notifier._busy_start_mono) < 2.0


def test_offhours_market_summary_from_tdx_index_bars_ssot():
    """验证休市/盘后当实时盘口返回空时，能够权威地从通达信日线收盘提取大盘数据 (SSOT 对齐通达信)"""
    cde = CapitalDragonEngine.get_instance()
    cde._bg_market_summary_cache = None

    # 模拟通达信日线返回包含昨日收盘 [-2] 与今日收盘 [-1]
    mock_b_sh = [
        {"amount": 746528047104.0, "vol": 432794304.0, "close": 3697.52},
        {"amount": 672414367744.0, "vol": 417789536.0, "close": 3648.30}
    ]
    mock_b_sz = [
        {"amount": 800000000000.0, "vol": 500000000.0, "close": 11300.0},
        {"amount": 788543897600.0, "vol": 490000000.0, "close": 11245.73}
    ]
    mock_b_cy = [
        {"amount": 400000000000.0, "vol": 200000000.0, "close": 2600.0},
        {"amount": 383305646080.0, "vol": 195000000.0, "close": 2548.15}
    ]
    mock_b_bj = [
        {"amount": 15000000000.0,  "vol": 10000000.0,  "close": 950.0},
        {"amount": 12076132352.0,  "vol": 9800000.0,   "close": 931.64}
    ]

    mock_fetcher = MagicMock()
    mock_fetcher._is_connected = True
    mock_fetcher.api = MagicMock()
    mock_fetcher.api.get_index_bars.side_effect = lambda cat, mkt, code, start, cnt: {
        (1, '000001'): mock_b_sh,
        (0, '399001'): mock_b_sz,
        (0, '399006'): mock_b_cy,
        (2, '899050'): mock_b_bj,
    }.get((mkt, code), [])

    with patch("ats.tdx_realtime_fetcher.TDXRealtimeFetcher.get_instance", return_value=mock_fetcher), \
         patch.object(cde, "_fetch_tdx_index_data", return_value={}):  # 模拟盘后实时五档盘口返回空
        
        cde._compute_market_summary_bg()

        # 验证权威通达信日线收盘数据被正确沉淀到缓存
        summary = cde.get_market_indices_and_volume_summary()
        assert summary is not None
        assert summary["total_amt"] > 0
        # 6724.1 + 7885.4 + 120.8 = 14730.3
        assert summary["sh_amt"] == pytest.approx(6724.14, rel=1e-2)
        assert summary["sz_amt"] == pytest.approx(7885.44, rel=1e-2)
        assert summary["bj_amt"] == pytest.approx(120.76, rel=1e-2)
        assert summary["cy_amt"] == pytest.approx(3833.06, rel=1e-2)
        assert "14730" in summary["formatted_html"]



def test_speak_text_respects_alert_manager_voice_enabled(monkeypatch):
    from ats import alert_notifier

    notifier = SimpleNamespace(
        is_voice_enabled=lambda: True, _voice_stop_event=threading.Event(),
        _voice_lock=threading.Lock(), _voice_threads=[],
    )
    manager = SimpleNamespace(enabled=False, voice_enabled=False, speak=MagicMock())
    monkeypatch.setattr("alert_manager.get_alert_manager", lambda: manager)
    monkeypatch.setitem(sys.modules, "pythoncom", None)
    message = "大盘成交量测试"
    AlertNotifier._speak_text(notifier, message)
    assert not notifier._voice_threads

    monkeypatch.setattr(alert_notifier, "_mute_audio_for_pytest", lambda: False)
    for enabled, voice_enabled in ((False, True), (True, False), (True, True)):
        manager.enabled = enabled
        manager.voice_enabled = voice_enabled
        AlertNotifier._speak_text(notifier, message)
        worker = notifier._voice_threads[-1]
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert (manager.enabled, manager.voice_enabled) == (enabled, voice_enabled)
        if not (enabled and voice_enabled):
            manager.speak.assert_not_called()
    manager.speak.assert_called_once_with(message, priority=0)


def test_market_volume_priority_and_complete_before_next_alert(qapp):
    """验证大盘整点播报在 AlertNotifier 队列中置顶优先，且播完前不切换下一条信号。"""
    notifier = AlertNotifier.get_instance()
    notifier._notify_queue.clear()
    notifier._is_busy = False
    notifier._current_item = None
    notifier._active_market_volume_token = None

    normal_item = {
        "type": "signal", "code": "600000", "name": "浦发银行",
        "reason": "测试普通信号", "score": 85.0, "win_rate": "80%",
        "parent": None, "source": "测试", "ts": time.time(), "alert_only": False,
    }
    mv_item = {
        "type": "market_volume", "code": "MARKET", "name": "全市大盘",
        "title": "📊 全市成交额播报 [盘中定时]", "message": "测试成交额",
        "voice_text": "全市成交额1.50万亿元，较同期放量500.0亿元，全天预估2.10万亿。",
        "parent": None, "ts": time.time(),
    }

    notifier._notify_queue.append(normal_item)
    notifier._enqueue_notification_item(mv_item)
    assert notifier._notify_queue[0]["type"] == "market_volume"

    captured_callbacks = []

    def fake_speak_text(text, key=None, on_finished=None):
        captured_callbacks.append((key, on_finished))

    with patch.object(notifier, "_speak_text", side_effect=fake_speak_text), \
         patch.object(notifier, "is_toast_enabled", return_value=False), \
         patch.object(notifier, "is_voice_enabled", return_value=True):
        notifier._process_queue()
        assert notifier._is_busy is True
        assert notifier._current_item["type"] == "market_volume"
        assert len(captured_callbacks) == 1
        assert captured_callbacks[0][0] == "MARKET_VOLUME"

        # 整点播报尚未结束时再次调度队列，不应切入下一条浦发银行
        notifier._process_queue()
        assert notifier._current_item["type"] == "market_volume"
        assert len(notifier._notify_queue) == 1

        # 模拟整点播报语音完全播放结束
        captured_callbacks[0][1]()
        for _ in range(15):
            qapp.processEvents()
            time.sleep(0.03)
            if notifier._current_item and notifier._current_item.get("code") == "600000":
                break
        assert notifier._current_item is not None
        assert notifier._current_item["code"] == "600000"
    notifier._notify_queue.clear()
    notifier._is_busy = False
    notifier._current_item = None
    notifier._active_market_volume_token = None


def test_alert_manager_market_volume_protected_from_interrupt_and_timeout():
    """验证 AlertManager 对大盘整点播报的防打断保护、队列置顶与自适应超时。"""
    import queue
    from types import SimpleNamespace
    from alert_manager import AlertManager, _speak_sapi

    # 1. _speak_sapi 在 protect_from_interrupt=True 时忽略 interrupt_event，完整播完返回 SUCCESS
    wait_calls = {"n": 0}

    class FakeSpeaker:
        def Speak(self, text, flags):
            self.last = (text, flags)

        def WaitUntilDone(self, ms):
            wait_calls["n"] += 1
            return wait_calls["n"] >= 3

    stop_ev = threading.Event()
    int_ev = threading.Event()
    int_ev.set()
    res = _speak_sapi(FakeSpeaker(), "全市成交额播报", stop_ev, int_ev, max_timeout=18.0, protect_from_interrupt=True)
    assert res == "SUCCESS"
    assert wait_calls["n"] == 3

    # 2. stop_current_speech 在 current_state['protected'] 为 True 时不触发 interrupt_event
    owner = AlertManager.__new__(AlertManager)
    owner.process = SimpleNamespace(is_alive=lambda: True)
    owner.cancel_queue = queue.Queue()
    owner.interrupt_event = threading.Event()
    owner._batch_lock = threading.Lock()
    owner._batch_data = {}
    owner._batch_timer = None
    owner.message_cooldowns = {}
    owner.current_state = {"key": "MARKET_VOLUME", "protected": True}
    owner.stop_current_speech(key=None)
    assert not owner.interrupt_event.is_set()

    # 3. _do_send_alert 将 MARKET_VOLUME 置入 voice_queue 队首
    owner.stop_event = threading.Event()
    owner.voice_enabled = True
    owner.global_last_alert = 0.0
    owner.voice_queue = queue.Queue()
    owner.voice_queue.put({"priority": 2, "message": "普通个股信号", "key": "600000", "timestamp": time.time()})
    owner._do_send_alert("全市成交额1.50万亿元", priority=0, key="MARKET_VOLUME")
    first = owner.voice_queue.get_nowait()
    second = owner.voice_queue.get_nowait()
    assert first["key"] == "MARKET_VOLUME"
    assert second["key"] == "600000"
