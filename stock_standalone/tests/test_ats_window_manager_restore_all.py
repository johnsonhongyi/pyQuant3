# -*- coding: utf-8 -*-
import json
import os
import sys
from unittest.mock import MagicMock, patch

from PyQt6.QtCore import QRect
from PyQt6.QtWidgets import QApplication

from ats.ui.ats_window_manager import ATSWindowManager


def _ensure_qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    return app


def _make_fake_win(cls_name: str = "FakeWin"):
    w = MagicMock()
    w.__class__ = type(cls_name, (), {})
    w.isVisible.return_value = True
    w.isMaximized.return_value = False
    w.is_hidden_state = False
    w.geometry.return_value = QRect(0, 0, 800, 600)
    return w


def test_restore_snapshot_auto_opens_all_9_windows(tmp_path):
    _ensure_qapp()
    cfg_file = tmp_path / "window_config.json"
    scale2_file = tmp_path / "scale2_window_config.json"

    snapshot_9 = {
        "slot": 1,
        "screen_count": 3,
        "windows": {
            "ats_main_window": {"x": 10, "y": 10, "width": 1200, "height": 800, "is_open": True, "screen_idx": 0},
            "dragon_leader_monitor_dialog": {"x": 100, "y": 100, "width": 600, "height": 500, "is_open": True, "screen_idx": 0},
            "daily_limit_up_dialog": {"x": 200, "y": 100, "width": 700, "height": 500, "is_open": True, "screen_idx": 1},
            "hot_sector_leaderboard_dialog": {"x": 300, "y": 100, "width": 700, "height": 500, "is_open": True, "screen_idx": 1},
            "sector_rotation_miner_dialog": {"x": 400, "y": 100, "width": 700, "height": 500, "is_open": True, "screen_idx": 1},
            "global_market_dialog": {"x": 500, "y": 100, "width": 700, "height": 500, "is_open": True, "screen_idx": 2},
            "multi_period_dialog": {"x": 600, "y": 100, "width": 700, "height": 500, "is_open": True, "screen_idx": 2},
            "fusion_ladder_dialog": {"x": 700, "y": 100, "width": 700, "height": 500, "is_open": True, "screen_idx": 2},
            "sbc_dialog_600519": {"x": 800, "y": 100, "width": 600, "height": 450, "is_open": True, "code": "600519", "screen_idx": 2},
        },
    }
    cfg_file.write_text(
        json.dumps({"ats_screen_group_3": {"snapshot_1": snapshot_9}}, ensure_ascii=False),
        encoding="utf-8",
    )

    mw = _make_fake_win("ATSMainWindow")
    dragon_w = _make_fake_win("DragonLeaderMonitorDialog")
    zt_w = _make_fake_win("DailyLimitUpDialog")
    hot_w = _make_fake_win("HotSectorLeaderboardDialog")
    miner_w = _make_fake_win("SectorRotationMinerDialog")
    global_w = _make_fake_win("GlobalMarketDialog")
    mp_w = _make_fake_win("MultiPeriodDialog")
    fusion_w = _make_fake_win("FusionLadderDialog")
    sbc_w = _make_fake_win("SBCIntradayChartDialog")

    mw.dragon_monitor_dialog = None
    mw.daily_limit_up_dialog = None
    mw.hot_sector_dialog = None
    mw._sector_rotation_miner_win = None

    def open_dragon(cold_start=False):
        mw.dragon_monitor_dialog = dragon_w

    def open_zt(cold_start=False):
        mw.daily_limit_up_dialog = zt_w

    def open_hot(cold_start=False):
        mw.hot_sector_dialog = hot_w

    def open_miner():
        mw._sector_rotation_miner_win = miner_w

    import ats.ui.global_market_dialog as real_gmd
    import ats.ui.multi_period_dialog as real_mpd
    import ats.ui.fusion_ladder_dialog as real_fld
    import ats.ui.intraday_strategy_dialog as real_isd

    def open_global():
        real_gmd._dialog_instance = global_w

    def open_mp():
        real_mpd._dialog_instance = mp_w

    def open_fusion():
        real_fld._INSTANCE = fusion_w
        return fusion_w

    def open_sbc(parent_win=None, code="", period_mode="10d"):
        return sbc_w

    mw.open_dragon_monitor = MagicMock(side_effect=open_dragon)
    mw.open_daily_limit_up_analyzer = MagicMock(side_effect=open_zt)
    mw.open_hot_sector_leaderboard = MagicMock(side_effect=open_hot)
    mw.open_sector_rotation_miner = MagicMock(side_effect=open_miner)
    mw.open_global_market_dialog = MagicMock(side_effect=open_global)
    mw.open_multi_period_tester = MagicMock(side_effect=open_mp)
    mw.open_fusion_ladder = MagicMock(side_effect=open_fusion)

    mgr = ATSWindowManager()
    mgr._config_file = str(cfg_file)
    mgr._get_dpi_scale_config_files = lambda: [str(cfg_file), str(scale2_file)]

    with patch.object(real_gmd, "_dialog_instance", None), \
         patch.object(real_mpd, "_dialog_instance", None), \
         patch.object(real_fld, "_INSTANCE", None), \
         patch.object(real_isd, "open_sbc_chart_dialog", side_effect=open_sbc), \
         patch("ats.ui.ats_window_manager.ATSWindowManager.collect_all_ats_windows", return_value={"ats_main_window": mw}):
        count, restored = mgr.restore_snapshot(slot=1, main_window=mw, source_screen_count=3)

    assert count == 9, f"restored={restored}"
    assert len(restored) == 9
    for w in (mw, dragon_w, zt_w, hot_w, miner_w, global_w, mp_w, fusion_w, sbc_w):
        w.setGeometry.assert_called_once()


def test_restore_snapshot_supports_legacy_qt_win_keys_and_scale2_fallback(tmp_path):
    _ensure_qapp()
    cfg_file = tmp_path / "window_config.json"
    scale2_file = tmp_path / "scale2_window_config.json"

    # 主配置为空，快照存在 scale2 中，且包含历史 qt_win_<ClassName>_<id> 键
    cfg_file.write_text("{}", encoding="utf-8")
    scale2_file.write_text(
        json.dumps(
            {
                "ats_screen_group_3": {
                    "snapshot_2": {
                        "slot": 2,
                        "screen_count": 3,
                        "windows": {
                            "ats_main_window": {"x": 20, "y": 20, "width": 1000, "height": 700, "is_open": True},
                            "qt_win_PinzhunLadderStandaloneWindow_998877": {"x": 120, "y": 120, "width": 700, "height": 500},
                            "qt_win_IPCTesterGUI_665544": {"x": 220, "y": 120, "width": 700, "height": 500},
                        },
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    mw = _make_fake_win("ATSMainWindow")
    ladder_w = _make_fake_win("PinzhunLadderStandaloneWindow")
    ipc_w = _make_fake_win("IPCTesterGUI")
    mw.ladder_monitor_win = None

    def open_ladder(code=None):
        mw.ladder_monitor_win = ladder_w

    mw.open_intraday_strategy_dialog = MagicMock(side_effect=open_ladder)
    mw.open_ipc_tester_dialog = MagicMock(return_value=ipc_w)

    mgr = ATSWindowManager()
    mgr._config_file = str(cfg_file)
    mgr._get_dpi_scale_config_files = lambda: [str(cfg_file), str(scale2_file)]

    with patch("ats.ui.ats_window_manager.ATSWindowManager.collect_all_ats_windows", return_value={"ats_main_window": mw}):
        count, restored = mgr.restore_snapshot(slot=2, main_window=mw, source_screen_count=3)

    assert count == 3
    assert set(restored) == {
        "ats_main_window",
        "qt_win_PinzhunLadderStandaloneWindow_998877",
        "qt_win_IPCTesterGUI_665544",
    }
    ladder_w.setGeometry.assert_called_once()
    ipc_w.setGeometry.assert_called_once()


def test_restore_snapshot_opens_all_4_distinct_distribution_dialogs(tmp_path):
    _ensure_qapp()
    cfg_file = tmp_path / "window_config.json"
    scale2_file = tmp_path / "scale2_window_config.json"

    # 复现生产环境真实 9 窗口结构（含 4 个无 bucket_idx 字段的 distribution_detail_dialog_0..3）
    payload = {
        "distribution_details_dialog_6": {"x": 1914, "y": 782, "width": 655, "height": 235},
        "distribution_details_dialog_7": {"x": 2173, "y": -684, "width": 660, "height": 232},
        "distribution_details_dialog_9": {"x": 1914, "y": 51, "width": 704, "height": 207},
        "distribution_details_dialog_999": {"x": 1035, "y": 321, "width": 884, "height": 227},
        "ats_manual_snapshot_1": {
            "slot": 1,
            "windows": {
                "ats_main_window": {"x": 105, "y": 81, "width": 1749, "height": 900, "is_open": True},
                "dragon_leader_monitor_dialog": {"x": 981, "y": 100, "width": 937, "height": 310, "is_open": True},
                "daily_limit_up_dialog": {"x": 914, "y": 200, "width": 1345, "height": 408, "is_open": True},
                "hot_sector_leaderboard_dialog": {"x": 914, "y": 300, "width": 1110, "height": 327, "is_open": True},
                "fusion_ladder_dialog": {"x": 132, "y": 329, "width": 1446, "height": 498, "is_open": True},
                "distribution_detail_dialog_0": {"x": 1264, "y": 782, "width": 655, "height": 235, "is_open": True},
                "distribution_detail_dialog_1": {"x": 2173, "y": -684, "width": 660, "height": 232, "is_open": True},
                "distribution_detail_dialog_2": {"x": 1215, "y": 51, "width": 704, "height": 207, "is_open": True},
                "distribution_detail_dialog_3": {"x": 1035, "y": 321, "width": 884, "height": 227, "is_open": True},
            },
        },
    }
    cfg_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    mw = _make_fake_win("ATSMainWindow")
    mw.dragon_monitor_dialog = None
    mw.daily_limit_up_dialog = None
    mw.hot_sector_dialog = None
    mw.open_dragon_monitor = MagicMock(side_effect=lambda cold_start=False: setattr(mw, "dragon_monitor_dialog", _make_fake_win("DragonLeaderMonitorDialog")))
    mw.open_daily_limit_up_analyzer = MagicMock(side_effect=lambda cold_start=False: setattr(mw, "daily_limit_up_dialog", _make_fake_win("DailyLimitUpDialog")))
    mw.open_hot_sector_leaderboard = MagicMock(side_effect=lambda cold_start=False: setattr(mw, "hot_sector_dialog", _make_fake_win("HotSectorLeaderboardDialog")))
    mw.open_fusion_ladder = MagicMock(return_value=_make_fake_win("FusionLadderDialog"))

    dist_chart = MagicMock()
    dist_chart._active_dialogs = []

    def fake_open_details(idx, restore_state=None, cold_start=False):
        assert cold_start is True
        for d in dist_chart._active_dialogs:
            if d.bucket_idx == idx:
                return
        w = _make_fake_win("DistributionDetailsDialog")
        w.bucket_idx = idx
        dist_chart._active_dialogs.append(w)

    dist_chart.open_details_dialog = MagicMock(side_effect=fake_open_details)
    mw.dist_chart = dist_chart

    mgr = ATSWindowManager()
    mgr._config_file = str(cfg_file)
    mgr._get_dpi_scale_config_files = lambda: [str(cfg_file), str(scale2_file)]

    with patch("ats.ui.ats_window_manager.ATSWindowManager.collect_all_ats_windows", return_value={"ats_main_window": mw}):
        count, restored = mgr.restore_snapshot(slot=1, main_window=mw, source_screen_count=3)

    assert count == 9
    opened_buckets = [d.bucket_idx for d in dist_chart._active_dialogs]
    assert opened_buckets == [6, 7, 9, 999]
    for d in dist_chart._active_dialogs:
        d.setGeometry.assert_called_once()


def test_restore_snapshot_reuses_existing_dist_dialog_by_bucket_not_index(tmp_path):
    _ensure_qapp()
    cfg_file = tmp_path / "window_config.json"
    scale2_file = tmp_path / "scale2_window_config.json"

    payload = {
        "distribution_details_dialog_6": {"x": 100, "y": 782, "width": 655, "height": 235},
        "distribution_details_dialog_999": {"x": 200, "y": 321, "width": 884, "height": 227},
        "ats_manual_snapshot_1": {
            "slot": 1,
            "windows": {
                "ats_main_window": {"x": 10, "y": 10, "width": 1200, "height": 800, "is_open": True},
                "distribution_detail_dialog_0": {"x": 100, "y": 782, "width": 655, "height": 235, "is_open": True},
                "distribution_detail_dialog_1": {"x": 200, "y": 321, "width": 884, "height": 227, "is_open": True},
            },
        },
    }
    cfg_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    mw = _make_fake_win("ATSMainWindow")
    existing_999 = _make_fake_win("DistributionDetailsDialog")
    existing_999.bucket_idx = 999

    dist_chart = MagicMock()
    dist_chart._active_dialogs = [existing_999]

    def fake_open_details(idx, restore_state=None, cold_start=False):
        for d in dist_chart._active_dialogs:
            if d.bucket_idx == idx:
                return
        w = _make_fake_win("DistributionDetailsDialog")
        w.bucket_idx = idx
        dist_chart._active_dialogs.append(w)

    dist_chart.open_details_dialog = MagicMock(side_effect=fake_open_details)
    mw.dist_chart = dist_chart

    mgr = ATSWindowManager()
    mgr._config_file = str(cfg_file)
    mgr._get_dpi_scale_config_files = lambda: [str(cfg_file), str(scale2_file)]

    # 只验证区间匹配，屏幕夹取由多屏测试覆盖。
    with patch("ats.ui.ats_window_manager.get_ordered_screens", return_value=[]), \
         patch("ats.ui.ats_window_manager.ATSWindowManager.collect_all_ats_windows",
               return_value={"ats_main_window": mw, "distribution_detail_dialog_0": existing_999}):
        count, _ = mgr.restore_snapshot(slot=1, main_window=mw, source_screen_count=3)

    assert count == 3
    assert [d.bucket_idx for d in dist_chart._active_dialogs] == [999, 6]
    # existing_999 应匹配到 dialog_1 (width=884, height=227) 而非 dialog_0 (width=655, height=235)
    geom_args = existing_999.setGeometry.call_args[0]
    assert geom_args[2] == 884 and geom_args[3] == 227
