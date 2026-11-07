import os
import sys
import tempfile
import pytest

# Ensure QApplication exists for Qt tests
from PyQt6.QtWidgets import QApplication
app = QApplication.instance()
if app is None:
    app = QApplication(sys.argv)

from ats.fusion.hot_pool import (
    StockSeatState,
    HotPoolState,
    save_hot_pool_state,
    load_hot_pool_state,
    load_previous_day_carry_states,
)
from ats.ui.fusion_ladder_dialog import FusionLadderDialog


def test_hot_pool_state_default_and_none_log_dir():
    """验证 load_hot_pool_state 与 save_hot_pool_state 在 log_dir 为空/None 时的健壮性"""
    with tempfile.TemporaryDirectory() as tmp_dir:
        state = HotPoolState()
        state.current_trade_date = "2026-11-05"
        st = StockSeatState(
            code="600000",
            trade_date="2026-11-05",
            seat="CORE_LEADER",
            price=12.34,
            pct=5.67,
            watch_score=88.5,
            alpha_vs_sector=3.21,
        )
        state.seats["600000"] = st

        # 写入
        ok = save_hot_pool_state(state, log_dir=tmp_dir)
        assert ok is True

        # 读取：指定目录
        loaded = load_hot_pool_state("2026-11-05", log_dir=tmp_dir)
        assert loaded is not None
        assert "600000" in loaded.seats
        loaded_st = loaded.seats["600000"]
        assert loaded_st.price == 12.34
        assert loaded_st.pct == 5.67
        assert loaded_st.seat == "CORE_LEADER"

        # 读取：log_dir 为 None 不崩溃
        loaded_none = load_hot_pool_state("2099-01-01", log_dir=None)
        assert loaded_none is None

        # load_previous_day_carry_states 在 log_dir 为 None 时不崩溃
        carry = load_previous_day_carry_states("2026-11-06", log_dir=tmp_dir)
        assert "600000" in carry
        assert carry["600000"].seat == "CORE_LEADER"

        carry_none = load_previous_day_carry_states("2026-11-06", log_dir=None)
        assert isinstance(carry_none, dict)


def test_fusion_ladder_dialog_log_dir_and_refresh_hot_pool():
    """验证 FusionLadderDialog 包含 log_dir 属性且 refresh_hot_pool 绝不报 AttributeError"""
    dlg = FusionLadderDialog()
    try:
        # 1. 验证 log_dir 属性存在且为有效字符串路径
        assert hasattr(dlg, "log_dir")
        assert isinstance(dlg.log_dir, str)
        assert len(dlg.log_dir) > 0
        assert "fusion_shadow" in dlg.log_dir

        # 2. 验证 tab 激活表格映射
        dlg.tabs.setCurrentIndex(1)
        active_tbl = dlg._get_active_table()
        assert active_tbl is dlg.tbl_hot_pool

        # 3. 验证调用 refresh_hot_pool 不抛出任何异常
        dlg.refresh_hot_pool()

        # 4. 验证 Tab 切换到 1 时也能自动调用 refresh_hot_pool
        dlg._on_tab_changed(1)
    finally:
        dlg.close()


def test_hot_pool_reason_cn_and_cross_day_lead_and_cross_process_toast(hot_pool_refresh):
    """验证理由中文转译纯正、跨日继承领先时差消歧为'跨日先手'、以及跨进程增量告警通知闭环"""
    import time
    from unittest.mock import patch, MagicMock, PropertyMock
    from ats.fusion.hot_pool import (
        translate_reason_to_cn,
        SectorPulse,
        CandidateActivation,
    )
    from ats.fusion.shadow import FusionShadow
    from ats.fusion.adapter import today_str

    # 1. 验证 translate_reason_to_cn 补齐的中文映射无下划线
    for key, expected_cn in [
        ("bottom_break_and_pulse_decay", "跌破基座且板块退潮"),
        ("trend_capacity_exceeded_eviction", "趋势席位超额末位淘汰"),
        ("bottom_capacity_exceeded_eviction", "底部席位超额末位淘汰"),
    ]:
        res = translate_reason_to_cn(key)
        assert res == expected_cn
        assert "_" not in res

    # 2. 构造跨日继承标的与淘汰标的，测试表格渲染
    with tempfile.TemporaryDirectory() as tmp_dir:
        cur_day = today_str()
        state = HotPoolState()
        state.current_trade_date = cur_day

        # 板块脉冲
        pulse = SectorPulse(
            sector_key="industry:通信设备",
            sector_type="industry",
            sector_name="通信设备",
            state="SUSTAINED",
            first_pulse_ts=time.time() - 300,
            active_count=5,
            valid_count=10,
            coverage_ratio=0.5,
        )
        state.sector_engine.pulses["industry:通信设备"] = pulse

        # 标的：跨日继承且因趋势席位超额末位淘汰
        yesterday_ts = time.time() - 86400
        st = StockSeatState(
            code="600000",
            trade_date=cur_day,
            seat="EVICTED",
            primary_sector="industry:通信设备",
            sector_confirm_state="SECTOR_CONFIRMED",
            watch_score=85.0,
            first_observed_ts=yesterday_ts,
            first_observed_ts_today=0.0,
            eviction_reason="trend_capacity_exceeded_eviction",
        )
        state.seats["600000"] = st
        cand = CandidateActivation(
            code="600000",
            trade_date=cur_day,
            ts=time.time(),
            source="cross_day_carry",
            reason="跨日继承",
            sector="industry:通信设备",
        )
        state.candidates["600000"] = cand

        save_hot_pool_state(state, log_dir=tmp_dir)

        dlg = FusionLadderDialog()
        try:
            if dlg.cmb_day.findText(cur_day) < 0:
                dlg.cmb_day.addItem(cur_day)
            dlg.cmb_day.setCurrentText(cur_day)
            dlg.cb_hp_seat.setCurrentText("全部席位 (含淘汰)")

            # 确保不命中同进程内存单例且指向临时 log_dir
            with patch.object(FusionLadderDialog, "log_dir", new_callable=PropertyMock, return_value=tmp_dir):
                with patch.object(FusionShadow, "get_active_instance", return_value=None):
                    hot_pool_refresh(dlg)

            # 断言表格行数
            assert dlg.tbl_hot_pool.rowCount() == 1

            col_confirm = dlg.tbl_hot_pool.item(0, 3).text()
            col_lead = dlg.tbl_hot_pool.item(0, 6).text()
            col_source = dlg.tbl_hot_pool.item(0, 14).text()
            col_reason = dlg.tbl_hot_pool.item(0, 17).text()

            assert col_confirm == "✅ 已确认"
            assert col_lead == "跨日先手"
            assert "86400" not in col_lead
            assert "_" not in col_lead
            assert col_source == "跨日继承"
            assert col_reason == "趋势席位超额末位淘汰"
            assert "_" not in col_reason

            # 3. 验证跨进程模式下新增一条新鲜告警时触发通知，而同进程模式下不重复触发
            assert getattr(dlg, "_hot_pool_initialized", False) is True

            fresh_alert = {
                "trade_date": cur_day,
                "code": "600000",
                "transition": "PROMOTED_TO_CORE_LEADER",
                "pulse_id": "pulse_test_1",
                "ts": time.time() - 10.0,
                "reason": "10v_structure_reclaim",
                "alert_reason": "【梯度热榜】浦发银行 晋级核心领涨：突破收复10V形态",
                "watch_score": 92.0,
            }
            state.alerts_log.append(fresh_alert)
            save_hot_pool_state(state, log_dir=tmp_dir)

            # 3.1 跨进程模式 (FusionShadow.get_active_instance() == None)
            dlg._enable_cross_process_toast = True
            with patch.object(FusionLadderDialog, "log_dir", new_callable=PropertyMock, return_value=tmp_dir):
                with patch.object(FusionShadow, "get_active_instance", return_value=None):
                    with patch("ats.alert_notifier.AlertNotifier.notify_special_signal") as mock_notify:
                        hot_pool_refresh(dlg)
                        assert mock_notify.called
                        call_kwargs = mock_notify.call_args[1]
                        assert call_kwargs["code"] == "600000"
                        assert "晋级核心领涨" in call_kwargs["reason"]

            # 3.2 同进程模式 (FusionShadow.get_active_instance() 返回含有 hot_pool 的活跃实例)
            dlg._seen_hot_pool_alert_keys = set()
            mock_shadow = MagicMock()
            mock_shadow.hot_pool = state
            with patch.object(FusionShadow, "get_active_instance", return_value=mock_shadow):
                with patch("ats.alert_notifier.AlertNotifier.notify_special_signal") as mock_notify2:
                    hot_pool_refresh(dlg)
                    assert not mock_notify2.called, "同进程模式下前台绝不重复发送通知"
        finally:
            dlg.close()
