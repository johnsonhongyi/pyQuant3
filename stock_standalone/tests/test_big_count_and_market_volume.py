# -*- coding: utf-8 -*-
"""
[BigCount] (count.ini) 日期追踪、跨日滚动、虚拟量比对齐，以及 ATS 状态栏/整点语音播报闭环测试
"""
import datetime
from unittest.mock import MagicMock, patch

import pytest
from configobj import ConfigObj
from PyQt6.QtWidgets import QApplication

from JSONData import realdatajson as rd
from JohnsonUtil import commonTips as cct
from ats.alert_notifier import AlertNotifier
from ats.capital_dragon_engine import CapitalDragonEngine


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_bigcount_legacy_ini_migration_preserves_date_and_baseline(tmp_path, monkeypatch):
    """无日期历史 count.ini 迁移：若 Sina 返回同日收盘数，反推 last_type2 并补齐 date / last_date。"""
    ini_path = tmp_path / "count.ini"
    cfg = ConfigObj(encoding="UTF8")
    cfg["BigCount"] = {"type2": "140393", "ratio": "1.1"}
    cfg.filename = str(ini_path)
    cfg.write()

    monkeypatch.setattr(rd, "get_conf_path", lambda fname: str(ini_path))
    monkeypatch.setattr(rd, "sina_json_Big_Count", lambda *a, **kw: 140393)
    rd._BIGCOUNT_MEM_CACHE.clear()

    now_dt = datetime.datetime(2026, 12, 10, 20, 30, 0)
    info = rd.get_big_count_info(write=True, now_dt=now_dt)

    assert info["big_now"] == 140393
    assert info["big_now_wan"] == 14.04
    assert info["date"] == "2026-12-10"
    assert info["last_date"] == "2026-12-09"
    assert info["last_type2"] == round(140393 / 1.1)
    assert info["ratio"] == pytest.approx(1.10, abs=0.02)
    assert info["big_v"] == 140393
    assert info["is_intraday"] is False

    saved = ConfigObj(str(ini_path), encoding="UTF8")["BigCount"]
    assert saved["date"] == "2026-12-10"
    assert saved["last_date"] == "2026-12-09"
    assert int(saved["last_type2"]) == info["last_type2"]


def test_bigcount_intraday_virtual_ratio_and_rollover(tmp_path, monkeypatch):
    """跨日滚动锁定 last_type2，盘中按 cct.get_work_time_ratio 对齐虚拟量比与预估全天。"""
    ini_path = tmp_path / "count.ini"
    cfg = ConfigObj(encoding="UTF8")
    cfg["BigCount"] = {
        "type2": "140000",
        "date": "2026-12-10",
        "ratio": "1.10",
        "big_v": "140000",
        "last_type2": "127273",
        "last_date": "2026-12-09",
    }
    cfg.filename = str(ini_path)
    cfg.write()

    monkeypatch.setattr(rd, "get_conf_path", lambda fname: str(ini_path))
    rd._BIGCOUNT_MEM_CACHE.clear()

    # 次日 2026-12-11 10:00（ratio_t = 0.35）
    now_1000 = datetime.datetime(2026, 12, 11, 10, 0, 0)
    expected_ratio_t = float(cct.get_work_time_ratio(resample="d", now_time=now_1000))
    assert expected_ratio_t == pytest.approx(0.35, abs=1e-4)

    # 今日大单为 58800（140000 * 0.35 * 1.20 = 58800 -> ratio=1.20x，big_v=168000）
    monkeypatch.setattr(rd, "sina_json_Big_Count", lambda *a, **kw: 58800)
    info1 = rd.get_big_count_info(write=True, now_dt=now_1000)

    assert info1["date"] == "2026-12-11"
    assert info1["last_date"] == "2026-12-10"
    assert info1["last_type2"] == 140000
    assert info1["big_now"] == 58800
    assert info1["big_now_wan"] == 5.88
    assert info1["ratio"] == 1.20
    assert info1["big_v"] == 168000
    assert info1["big_v_wan"] == 16.80
    assert info1["is_intraday"] is True

    # 同日 14:00 继续推进，last_type2 必须保持 140000 不被盘中写入覆盖
    now_1400 = datetime.datetime(2026, 12, 11, 14, 0, 0)
    expected_ratio_1400 = float(cct.get_work_time_ratio(resample="d", now_time=now_1400))
    assert expected_ratio_1400 == pytest.approx(0.80, abs=1e-4)

    monkeypatch.setattr(rd, "sina_json_Big_Count", lambda *a, **kw: 123200)
    info2 = rd.get_big_count_info(write=True, force_refresh=True, now_dt=now_1400)
    assert info2["last_type2"] == 140000
    assert info2["last_date"] == "2026-12-10"
    assert info2["big_now"] == 123200
    assert info2["ratio"] == 1.10
    assert info2["big_v"] == 154000

    # 兼容旧接口 getconfigBigCount 返回 [big_now, bigRt, big_v]
    with patch.object(rd, "get_big_count_info", return_value=info2):
        legacy_list = rd.getconfigBigCount(write=False)
    assert legacy_list == [123200, 1.10, 154000]


def test_bigcount_preopen_and_stale_guard(tmp_path, monkeypatch):
    """开盘前 (<09:25) 与开盘瞬间未清零旧数据保护：绝不放大 20x 污染今日记录。"""
    ini_path = tmp_path / "count.ini"
    cfg = ConfigObj(encoding="UTF8")
    cfg["BigCount"] = {
        "type2": "140393",
        "date": "2026-12-10",
        "ratio": "1.10",
        "big_v": "140393",
        "last_type2": "127630",
        "last_date": "2026-12-09",
    }
    cfg.filename = str(ini_path)
    cfg.write()

    monkeypatch.setattr(rd, "get_conf_path", lambda fname: str(ini_path))
    rd._BIGCOUNT_MEM_CACHE.clear()

    # 09:22（竞价前）应保留昨日收盘快照，effective_ratio_t == 1.0，而非除以 0.05
    monkeypatch.setattr(rd, "sina_json_Big_Count", lambda *a, **kw: 999999)
    pre_info = rd.get_big_count_info(write=True, now_dt=datetime.datetime(2026, 12, 11, 9, 22, 0))
    assert pre_info["date"] == "2026-12-10"
    assert pre_info["big_now"] == 140393
    assert pre_info["ratio"] == 1.10
    assert pre_info["ratio_t"] == 1.0

    # 09:26 若新浪仍残留昨日 140393，触发 stale_guard 不把昨日值误写入今日，且明确标记非当前交易日数据
    monkeypatch.setattr(rd, "sina_json_Big_Count", lambda *a, **kw: 140393)
    stale_info = rd.get_big_count_info(write=True, force_refresh=True, now_dt=datetime.datetime(2026, 12, 11, 9, 26, 0))
    assert stale_info["source"] == "stale_guard"
    assert stale_info["date"] == "2026-12-10"
    assert stale_info["active_trade_date"] == "2026-12-11"
    assert stale_info["is_current_trade_date"] is False


def test_bigcount_weekend_uses_latest_trade_date(tmp_path, monkeypatch):
    """周末非交易日自动对齐最近交易日，不错误归属到周六日期。"""
    ini_path = tmp_path / "count.ini"
    cfg = ConfigObj(encoding="UTF8")
    cfg["BigCount"] = {
        "type2": "150000",
        "date": "2026-12-11",
        "ratio": "1.07",
        "big_v": "150000",
        "last_type2": "140393",
        "last_date": "2026-12-10",
    }
    cfg.filename = str(ini_path)
    cfg.write()

    monkeypatch.setattr(rd, "get_conf_path", lambda fname: str(ini_path))
    monkeypatch.setattr(rd, "sina_json_Big_Count", lambda *a, **kw: 150000)
    rd._BIGCOUNT_MEM_CACHE.clear()

    sat_dt = datetime.datetime(2026, 12, 12, 11, 0, 0)
    info = rd.get_big_count_info(write=True, now_dt=sat_dt)
    assert info["date"] == "2026-12-11"
    assert info["last_date"] == "2026-12-10"
    assert info["ratio"] == 1.07
    assert info["is_intraday"] is False
    assert info["is_current_trade_date"] is True


def test_capital_dragon_engine_and_voice_broadcast_include_big_count(qapp):
    """验证 CapitalDragonEngine 状态栏摘要、整点 Toast 与语音播报均严格按 XX.X万 与 X.XX倍 格式输出。"""
    cde = CapitalDragonEngine()
    extracted = {
        "sh": {"amount_yi": 8037.8, "vol_ratio": 1.09},
        "sz": {"amount_yi": 8635.0, "vol_ratio": 1.07},
        "cy": {"amount_yi": 4010.2, "vol_ratio": 1.15},
        "bj": {"amount_yi": 115.0, "vol_ratio": 1.12},
    }
    prev_data = {"total": 14313.4}
    bc_intraday = {
        "big_now": 84000,
        "big_now_wan": 8.4,
        "ratio": 1.25,
        "big_v": 168000,
        "big_v_wan": 16.8,
        "last_type2": 134400,
        "last_type2_wan": 13.44,
        "date": "2026-12-10",
        "last_date": "2026-12-09",
        "is_intraday": True,
        "is_current_trade_date": True,
    }
    now_intraday = datetime.datetime(2026, 12, 10, 10, 30, 0)
    summary = cde._build_summary_result(extracted, prev_data, now_intraday, big_count_info=bc_intraday)

    assert summary["big_count"] == 84000
    assert summary["big_count_wan"] == 8.4
    assert summary["big_count_ratio"] == 1.25
    assert summary["big_count_date"] == "2026-12-10"
    assert summary["big_count_is_current_trade_date"] is True
    assert "大单" in summary["formatted_html"]
    assert "8.4万" in summary["formatted_html"]
    assert "量比1.2倍" in summary["formatted_html"] or "量比1.3倍" in summary["formatted_html"]
    assert "大单8.4万,量比1." in summary["plain_text"]
    assert "[2026-12-10]" in summary["tooltip_text"]
    assert "[2026-12-09]" in summary["tooltip_text"]

    # 测试 AlertNotifier.notify_market_volume 语音与 Toast 文本
    notifier = AlertNotifier.get_instance()
    captured = []
    with patch.object(notifier, "_enqueue_notification_item", side_effect=lambda it: captured.append(it)), \
         patch.object(notifier, "sig_notify_request") as mock_sig:
        notifier.notify_market_volume(summary)
        item = captured[0] if captured else mock_sig.emit.call_args[0][0]

    assert "，大单8.4万，量比1.25倍，预估全天16.8万。" in item["voice_text"]
    assert "• 大单监控: 8.4万 (1.25x) | 预估全天: 16.8万" in item["message"]

    # 测试收盘后播报
    bc_close = dict(bc_intraday, big_now=140393, big_now_wan=14.04, ratio=1.10, big_v=140393, big_v_wan=14.04, is_intraday=False)
    now_close = datetime.datetime(2026, 12, 10, 15, 0, 0)
    summary_close = cde._build_summary_result(extracted, prev_data, now_close, big_count_info=bc_close)
    captured_close = []
    with patch.object(notifier, "_enqueue_notification_item", side_effect=lambda it: captured_close.append(it)), \
         patch.object(notifier, "sig_notify_request") as mock_sig2:
        notifier.notify_market_volume(summary_close)
        item_close = captured_close[0] if captured_close else mock_sig2.emit.call_args[0][0]

    assert "全市收盘总成交额" in item_close["voice_text"]
    assert "，大单14.0万，量比1.10倍。" in item_close["voice_text"]
    assert "• 大单监控: 14.0万 (1.10x) [2026-12-10]" in item_close["message"]


def test_main_window_announcement_enriches_big_count_and_guards_stale_or_holiday(qapp, tmp_path, monkeypatch):
    """验证整点播报对当日有效 BigCount 进行补全播报，且拦截跨日过期 BigCount 与法定节假日。"""
    from ats.ui.main_window import ATSMainWindow

    ini_path = tmp_path / "count.ini"
    cfg = ConfigObj(encoding="UTF8")
    cfg["BigCount"] = {
        "type2": "140393",
        "date": "2026-12-10",
        "ratio": "1.10",
        "big_v": "140393",
        "last_type2": "127630",
        "last_date": "2026-12-09",
    }
    cfg.filename = str(ini_path)
    cfg.write()

    monkeypatch.setattr(rd, "get_conf_path", lambda fname: str(ini_path))
    rd._BIGCOUNT_MEM_CACHE.clear()

    cde = CapitalDragonEngine()
    stale_summary = {
        "total_amt": 16787.8,
        "diff_amt": 2474.4,
        "diff_str": "+2474.4亿",
        "diff_label": "较昨",
        "is_intraday": False,
        "ratio_t": 1.0,
        "sh_vr": 1.09,
        "sz_vr": 1.07,
        "cy_vr": 1.15,
        "bj_vr": 1.12,
        "formatted_html": "全市: 16787.8亿",
        "plain_text": "全市: 16787.8亿",
        "tooltip_text": "统计",
    }

    window = ATSMainWindow.__new__(ATSMainWindow)
    window._announced_market_volume_slots = set()
    window.current_df = None

    now_dt = datetime.datetime(2026, 12, 10, 15, 0, 0)
    notifier_inst = MagicMock()

    with patch.object(CapitalDragonEngine, "get_instance", return_value=cde), \
         patch.object(cde, "get_market_indices_and_volume_summary", return_value=stale_summary), \
         patch.object(AlertNotifier, "get_instance", return_value=notifier_inst), \
         patch("JohnsonUtil.commonTips.get_work_day_status", return_value=True):
        window._check_market_volume_announcement(now_dt=now_dt)

    assert notifier_inst.notify_market_volume.called
    sent_summary = notifier_inst.notify_market_volume.call_args[0][0]
    assert sent_summary["big_count"] == 140393
    assert sent_summary["big_count_wan"] == 14.04
    assert sent_summary["big_count_ratio"] == 1.10
    assert "大单14.0万,量比1.1倍" in sent_summary["plain_text"]

    # 1. 次日 2026-12-11 10:00 若本地仅存昨日 2026-12-10 缓存且尚未拉到今日数，整点播报不得把昨日大单当今日播报
    notifier_inst.reset_mock()
    window._announced_market_volume_slots = set()
    stale_prev_day_summary = dict(sent_summary, is_intraday=True)
    with patch.object(CapitalDragonEngine, "get_instance", return_value=cde), \
         patch.object(cde, "get_market_indices_and_volume_summary", return_value=stale_prev_day_summary), \
         patch.object(AlertNotifier, "get_instance", return_value=notifier_inst), \
         patch("JohnsonUtil.commonTips.get_work_day_status", return_value=True):
        window._check_market_volume_announcement(now_dt=datetime.datetime(2026, 12, 11, 10, 0, 0))

    assert notifier_inst.notify_market_volume.called
    next_sent = notifier_inst.notify_market_volume.call_args[0][0]
    assert next_sent["big_count"] == 0
    assert next_sent["big_count_is_current_trade_date"] is False

    # 2. 法定节假日周一~周五（如 2026-10-01 国庆节）不触发整点播报
    notifier_inst.reset_mock()
    window._announced_market_volume_slots = set()
    with patch.object(CapitalDragonEngine, "get_instance", return_value=cde), \
         patch.object(AlertNotifier, "get_instance", return_value=notifier_inst), \
         patch("JohnsonUtil.commonTips.get_work_day_status", return_value=True):
        window._check_market_volume_announcement(now_dt=datetime.datetime(2026, 10, 1, 10, 0, 0))
    assert not notifier_inst.notify_market_volume.called
