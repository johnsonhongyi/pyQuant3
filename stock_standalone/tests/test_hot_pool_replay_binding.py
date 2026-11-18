"""热榜回放投影不受生产空快照遮蔽，且不能发送实盘通知。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt6.QtWidgets import QApplication, QComboBox, QLabel, QTableWidget

import ats.ui.fusion_ladder_dialog as ui
from ats.fusion.hot_pool import HotPoolState, StockSeatState


DAY = "2026-11-09"


def test_manual_log_reaches_existing_app_sink_when_module_info_is_disabled(monkeypatch, tmp_path):
    import logging

    app_logger = logging.Logger("isolated.app", level=logging.INFO)
    output = tmp_path / "manual_refresh.log"
    sink = logging.FileHandler(output, encoding="utf-8")
    app_logger.addHandler(sink)
    module_logger = logging.Logger("isolated.hotpool.module", level=logging.WARNING)
    monkeypatch.setattr(ui, "logger", module_logger)
    monkeypatch.setitem(ui.sys.modules, "JohnsonUtil.LoggerFactory", SimpleNamespace(_GLOBAL_LOGGER=app_logger))
    try:
        ui._hot_pool_log(logging.INFO, "[HotPoolManual] request=%s completed", 7)
        sink.flush()
        assert "[HotPoolManual] request=7 completed" in output.read_text(encoding="utf-8")
    finally:
        sink.close()


@pytest.fixture
def dialog(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui, "name_of", lambda code: "隔离样例")
    day = QComboBox()
    day.addItem(DAY)
    seat = QComboBox()
    seat.addItem("全部在池 (核心+趋势+底部)")
    table = QTableWidget(0, 18)
    value = SimpleNamespace(cmb_day=day, cb_hp_seat=seat, cb_hp_pulse=QComboBox(),
        tbl_hot_pool=table, lbl_hp_stats=QLabel(), lbl_status=QLabel(), log_dir="isolated",
        _start_hot_pool_poll=Mock(), _consume_hot_pool_alerts=Mock(),
        _num_item=ui.FusionLadderDialog._num_item, _app=app)
    value._fill_table_hint = lambda tbl, txt: ui.FusionLadderDialog._fill_table_hint(value, tbl, txt)
    value._hot_pool_filtered_count = lambda state: ui.FusionLadderDialog._hot_pool_filtered_count(value, state)
    value._hot_pool_manual_metrics = lambda state: ui.FusionLadderDialog._hot_pool_manual_metrics(value, state)
    yield value
    for widget in (day, seat, table, value.cb_hp_pulse, value.lbl_hp_stats, value.lbl_status):
        widget.close()


def result(seats=None):
    return SimpleNamespace(day=DAY, hot_pool_seats=seats or {}, hot_pool_candidates={},
        meta={"hot_pool_enabled": True, "hot_pool_diagnostics": {
            "quote_count": 5, "fresh_quote_count": 3, "structure_qualified": 1,
            "source": "replay_bar"}})


def test_empty_filter_then_cancel_restores_same_snapshot(dialog):
    state = HotPoolState()
    state.current_trade_date = DAY
    state.seats["000001"] = StockSeatState("000001", DAY, seat="TREND_WATCH", price=10,
        evidence={"structure_strength": {"stage":"TREND_HOLD", "score":80}})
    dialog._hot_pool_loaded_snapshot = (DAY, "isolated", state, False)
    dialog._hp_options = dict(quality="all", limit=60, cap_only=False)
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert dialog.tbl_hot_pool.item(0, 1).text() == "000001"
    dialog._hp_options["cap_only"] = True
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert "清空筛选" in dialog.tbl_hot_pool.item(0, 0).text()
    dialog._hp_options["cap_only"] = False
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert dialog.tbl_hot_pool.item(0, 1).text() == "000001"


def test_replay_overrides_empty_production_snapshot_and_stays_silent(dialog):
    dialog._hot_pool_loaded_snapshot = (DAY, "isolated", HotPoolState(), False)
    stock = StockSeatState("601188", DAY, seat="TREND_WATCH", price=4.19, pct=9.97,
        evidence={"structure_strength": {"stage": "BREAKOUT", "qualified": True, "score": 110}})
    dialog._result = result({"601188": stock.to_dict()})
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert dialog.tbl_hot_pool.item(0, 1).text() == "601188"
    assert "回放" in dialog.lbl_hp_stats.text()
    assert "结构突破" in dialog.tbl_hot_pool.item(0, 14).text()
    dialog._consume_hot_pool_alerts.assert_not_called()
    dialog._start_hot_pool_poll.assert_not_called()


def test_empty_replay_reports_data_funnel_without_production_poll(dialog):
    dialog._result = result()
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert "帧报价5 / 帧内新鲜3" in dialog.tbl_hot_pool.item(0, 0).text()
    assert "回放" in dialog.lbl_hp_stats.text()
    dialog._start_hot_pool_poll.assert_not_called()


def test_legacy_live_snapshot_reports_missing_diagnostics_instead_of_zero(dialog):
    state = HotPoolState()
    state.current_trade_date = DAY
    state.candidates["000001"] = object()
    dialog._hot_pool_loaded_snapshot = (DAY, "isolated", state, False)

    ui.FusionLadderDialog.refresh_hot_pool(dialog)

    text = dialog.tbl_hot_pool.item(0, 0).text()
    assert "行情诊断缺失" in text
    assert "候选1" in text
    assert "报价0" not in text
    assert "写入进程" in dialog.lbl_hp_stats.text()


def test_continuous_history_is_visible_without_fabricating_realtime_price(dialog):
    from ats.fusion.hot_pool_history import record_strength
    import time
    state = HotPoolState()
    state.current_trade_date = DAY
    previous = time.mktime(time.strptime("2026-11-06 14:50:00", "%Y-%m-%d %H:%M:%S"))
    history = {}
    record_strength(history, "000001", "2026-11-06", previous, 10.5,
                    dict(stage="TREND_HOLD", score=85, qualified=True, vwap_supported=True), "minute_proxy")
    state.merge_observation_history(history, DAY, previous + 3 * 86400)
    dialog._hot_pool_loaded_snapshot = (DAY, "isolated", state, False)

    ui.FusionLadderDialog.refresh_hot_pool(dialog)

    assert "历史轨迹" in dialog.tbl_hot_pool.item(0, 0).text()
    assert dialog.tbl_hot_pool.item(0, 5).text() == "历史85.00"
    assert dialog.tbl_hot_pool.item(0, 7).text() == "--"
    assert dialog.tbl_hot_pool.item(0, 8).text() == "--"
    assert "历史11-06" in dialog.tbl_hot_pool.item(0, 12).text()
    assert "连续强弱轨迹" in dialog.tbl_hot_pool.item(0, 14).toolTip()
    assert 'width="420"' in dialog.tbl_hot_pool.item(0, 14).toolTip()
    assert "85.00" in dialog.tbl_hot_pool.item(0, 14).toolTip()
    assert all(not dialog.tbl_hot_pool.item(0, col).toolTip()
               for col in range(18) if col != 14)
    assert dialog.tbl_hot_pool.item(0, 14).data(ui.Qt.ItemDataRole.UserRole + 101)



def test_stopped_live_writer_cannot_leave_prices_or_counts_visually_fresh(dialog):
    import time
    state = HotPoolState()
    old = time.time() - 120
    state.seats["000001"] = StockSeatState("000001", DAY, seat="TREND_WATCH", price=10.5,
        pct=3, last_valid_ts=old, evidence={"freshness": "same_day", "last_quote_ts": old})
    dialog._hot_pool_loaded_snapshot = (DAY, "isolated", state, False)
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert "待更新" in dialog.tbl_hot_pool.item(0, 0).text()
    assert dialog.tbl_hot_pool.item(0, 7).text() == "--"
    assert "趋势:0" in dialog.lbl_hp_stats.text()
    assert ui.FusionLadderDialog._hot_pool_manual_metrics(dialog, state)["main"] == 0


def test_replay_projection_keeps_detached_continuous_history(dialog):
    replay = result()
    replay.meta["hot_pool_history"] = {"000001": [dict(trade_date=DAY, score=85)]}
    state = ui._replay_hot_pool_state(replay)
    replay.meta["hot_pool_history"]["000001"][0]["score"] = 0
    assert state.observation_history["000001"][0]["score"] == 85


def test_cross_day_history_flag_does_not_keep_broken_stock_in_default_pool(dialog):
    state = HotPoolState()
    state.seats["000001"] = StockSeatState("000001", DAY, seat="EVICTED",
        evidence={"historical_observation": True, "freshness": "stale"})
    dialog._hot_pool_loaded_snapshot = (DAY, "isolated", state, False)
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert "筛选无在席" in dialog.tbl_hot_pool.item(0, 0).text()
    assert ui.FusionLadderDialog._hot_pool_filtered_count(dialog, state) == 0


def test_manual_shadow_source_can_replace_replay(dialog):
    dialog._result = result()
    dialog._hot_pool_use_replay = False
    state = HotPoolState()
    state.seats["300949"] = StockSeatState("300949", DAY, seat="TREND_WATCH")
    dialog._hot_pool_loaded_snapshot = (DAY, "isolated", state, True)
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert dialog.tbl_hot_pool.item(0, 1).text() == "300949"
    assert "实盘观察" in dialog.lbl_hp_stats.text()
    dialog._consume_hot_pool_alerts.assert_called_once_with(state, True, DAY)


def test_replay_retains_last_valid_price_with_explicit_label(dialog):
    stock = StockSeatState("601188", DAY, seat="TREND_WATCH", price=4.19,
        evidence={"freshness": "stale", "last_quote_ts": 1794207660.0})
    dialog._result = result({"601188": stock.to_dict()})
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert "末次有效观察" in dialog.tbl_hot_pool.item(0, 0).text()
    assert dialog.tbl_hot_pool.item(0, 7).text() == "4.19"
    assert "回放留存" in dialog.tbl_hot_pool.item(0, 14).toolTip()
    dialog._consume_hot_pool_alerts.assert_not_called()


def test_default_pool_shows_capacity_reserve_as_tracked_not_broken(dialog):
    stock = StockSeatState("600001", DAY, seat="EVICTED", price=12.3,
        eviction_reason="trend_capacity_exceeded_eviction", evidence={
            "freshness": "same_day", "tracking_reserve": True, "tracking_score": 95,
            "tracking_reserve_bars": 7, "structure_strength": {
                "stage": "TREND_HOLD", "qualified": True, "vwap_supported": True}})
    dialog._result = result({"600001": stock.to_dict()})
    ui.FusionLadderDialog.refresh_hot_pool(dialog)
    assert "候补持续跟踪" in dialog.tbl_hot_pool.item(0, 0).text()
    assert dialog.tbl_hot_pool.item(0, 5).text() == "95"
    assert dialog.tbl_hot_pool.item(0, 15).text() == "7"
    assert "主榜让位" in dialog.tbl_hot_pool.item(0, 17).text()
    assert "候补:1" in dialog.lbl_hp_stats.text()
    dialog._consume_hot_pool_alerts.assert_not_called()


def test_manual_refresh_forces_async_live_poll_with_visible_request_feedback(dialog, caplog):
    dialog._result = None
    dialog._hot_pool_use_replay = False

    with caplog.at_level("INFO", logger=ui.__name__):
        ui.FusionLadderDialog._manual_refresh_hot_pool(dialog)

    dialog._start_hot_pool_poll.assert_called_once()
    args, kwargs = dialog._start_hot_pool_poll.call_args
    assert args == (DAY,)
    assert kwargs["force"] is True
    assert kwargs["request_id"] == 1
    assert kwargs["request_generation"] == 0
    assert "手动刷新#1" in dialog.lbl_hp_stats.text()
    assert "后台读取中" in dialog.lbl_status.text()
    assert f"request=1 day={DAY} source=live_poll start" in caplog.text


def test_manual_refresh_in_replay_mode_only_reprojects_existing_result(dialog, caplog):
    dialog._result = result()
    dialog.refresh_hot_pool = Mock()

    with caplog.at_level("INFO", logger=ui.__name__):
        ui.FusionLadderDialog._manual_refresh_hot_pool(dialog)

    dialog.refresh_hot_pool.assert_called_once_with()
    dialog._start_hot_pool_poll.assert_not_called()
    assert "回放已重新展示（未重算）" in dialog.lbl_hp_stats.text()
    assert "source=replay_existing" in caplog.text


def test_legacy_non_hot_pool_result_falls_back_to_forced_live_poll(dialog):
    dialog._result = SimpleNamespace(day=DAY, meta={}, hot_pool_seats={}, hot_pool_candidates={})
    dialog._hot_pool_use_replay = True

    ui.FusionLadderDialog._manual_refresh_hot_pool(dialog)

    dialog._start_hot_pool_poll.assert_called_once()
    assert dialog._start_hot_pool_poll.call_args.kwargs["force"] is True
    assert "实盘观察" in dialog.lbl_hp_stats.text()


def test_replay_manual_stats_count_active_reserve_and_filtered_rows(dialog):
    core = StockSeatState("000001", DAY, seat="CORE_LEADER")
    reserve = StockSeatState("000002", DAY, seat="EVICTED",
                             evidence={"tracking_reserve": True})
    evicted = StockSeatState("000003", DAY, seat="EVICTED")
    ignored = StockSeatState("000004", DAY, seat="NONE")
    replay_result = result({s.code: s.to_dict() for s in (core, reserve, evicted, ignored)})
    dialog._result = replay_result
    dialog.refresh_hot_pool = Mock()

    ui.FusionLadderDialog._manual_refresh_hot_pool(dialog)

    text = dialog.lbl_hp_stats.text()
    assert "来源:replay_bar" in text
    assert "快照报价:5/快照新鲜:3" in text
    assert "主榜:1" in text
    assert "候补:1" in text
    assert "淘汰:1" in text
    assert "筛选:2" in text


def test_day_combo_change_invalidates_pending_manual_refresh(dialog):
    dialog.tabs = SimpleNamespace(currentIndex=lambda: 1)
    dialog.refresh_hot_pool = Mock()
    dialog._hot_pool_selection_generation = 0
    dialog._hot_pool_manual_request_id = 9
    dialog._live_sig = "old"
    dialog._tab_signatures = {}
    dialog.cmb_day.addItem("2026-11-06")
    dialog.cmb_day.currentTextChanged.connect(
        lambda text: ui.FusionLadderDialog._on_day_changed(dialog, text))

    dialog.cmb_day.setCurrentText("2026-11-06")

    assert dialog._hot_pool_selection_generation == 1
    assert dialog._hot_pool_manual_request_id is None
    dialog.refresh_hot_pool.assert_called_once_with()


def test_manual_result_from_previous_log_directory_is_discarded(dialog, caplog):
    class FinishedThread:
        def is_alive(self):
            return False

    class Timer:
        def stop(self):
            pass

    dialog._hot_pool_poll_thread = FinishedThread()
    dialog._hot_pool_result_timer = Timer()
    dialog._hot_pool_manual_request_id = 5
    dialog._hot_pool_selection_generation = 0
    dialog.log_dir = "new-log-dir"
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)
    dialog._hot_pool_poll_pending = None
    dialog._hot_pool_poll_result = {
        "request": {"day": DAY, "log_dir": "old-log-dir", "request_id": 5,
                    "request_generation": 0, "manual_started": 1.0},
        "snapshot": (DAY, "old-log-dir", HotPoolState(), True),
    }

    with caplog.at_level("INFO", logger=ui.__name__):
        ui.FusionLadderDialog._finish_hot_pool_poll(dialog)

    assert getattr(dialog, "_hot_pool_loaded_snapshot", None) is None
    assert "discarded stale result" in caplog.text


def test_old_auto_poll_keeps_pending_manual_feedback_and_dispatches_it(dialog, monkeypatch):
    callbacks = []

    class FinishedThread:
        def is_alive(self):
            return False

    class Timer:
        def stop(self):
            pass

    class TimerApi:
        @staticmethod
        def singleShot(_delay, callback):
            callbacks.append(callback)

    class Tabs:
        def currentIndex(self):
            return 1

    monkeypatch.setattr(ui, "QTimer", TimerApi)
    dialog._hot_pool_poll_thread = FinishedThread()
    dialog._hot_pool_result_timer = Timer()
    dialog._hot_pool_manual_request_id = 12
    dialog._hot_pool_selection_generation = 0
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)
    dialog._hot_pool_poll_pending = {
        "day": DAY, "log_dir": "isolated", "force": True, "request_id": 12,
        "request_generation": 0, "manual_started": 1.0,
    }
    dialog.lbl_hp_stats.setText("手动刷新#12 请求已提交，后台读取中")
    dialog.refresh_hot_pool = Mock()
    dialog.isVisible = lambda: True
    dialog.isMinimized = lambda: False
    dialog.tabs = Tabs()
    state = HotPoolState()
    dialog._hot_pool_poll_result = {
        "request": {"day": DAY, "log_dir": "isolated", "request_id": None},
        "snapshot": (DAY, "isolated", state, True),
    }

    ui.FusionLadderDialog._finish_hot_pool_poll(dialog)

    assert dialog.lbl_hp_stats.text() == "手动刷新#12 请求已提交，后台读取中"
    dialog.refresh_hot_pool.assert_not_called()
    assert dialog._hot_pool_loaded_snapshot[2] is state
    assert len(callbacks) == 1
    dialog._start_hot_pool_poll = Mock()
    callbacks[0]()
    dialog._start_hot_pool_poll.assert_called_once_with(
        DAY, force=True, request_id=12, request_generation=0, manual_started=1.0)


def test_manual_poll_pending_merge_preserves_latest_live_request(dialog, caplog):
    class RunningThread:
        def is_alive(self):
            return True

    dialog._hot_pool_poll_thread = RunningThread()
    dialog._hot_pool_manual_request_id = 7
    dialog._hot_pool_selection_generation = 0
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)
    dialog._hot_pool_poll_pending = {
        "day": DAY, "log_dir": "isolated", "force": True, "request_id": 7,
        "request_generation": 0, "manual_started": 1.0,
    }

    with caplog.at_level("INFO", logger=ui.__name__):
        ui.FusionLadderDialog._start_hot_pool_poll(dialog, DAY)

    assert dialog._hot_pool_poll_pending["request_id"] == 7
    assert "HotPoolPoll" not in caplog.text


def test_repeated_manual_clicks_coalesce_to_latest_request(dialog):
    class RunningThread:
        def is_alive(self):
            return True

    dialog._result = None
    dialog._hot_pool_use_replay = False
    dialog._hot_pool_poll_thread = RunningThread()
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)
    dialog._start_hot_pool_poll = lambda *args, **kwargs: ui.FusionLadderDialog._start_hot_pool_poll(dialog, *args, **kwargs)

    ui.FusionLadderDialog._manual_refresh_hot_pool(dialog)
    ui.FusionLadderDialog._manual_refresh_hot_pool(dialog)

    assert dialog._hot_pool_poll_pending["request_id"] == 2
    assert dialog._hot_pool_manual_request_id == 2


def test_async_poll_exception_logs_traceback_and_shows_failure(dialog, monkeypatch, caplog):
    import ats.fusion.hot_pool as hot_pool_module
    import ats.fusion.shadow as shadow_module

    class Signal:
        def connect(self, callback):
            self.callback = callback

    class Timer:
        def __init__(self, *_args):
            self.timeout = Signal()

        def setInterval(self, _interval):
            pass

        def start(self):
            pass

        def stop(self):
            pass

    class ImmediateThread:
        def __init__(self, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

        def is_alive(self):
            return False

    monkeypatch.setattr(ui, "QTimer", Timer)
    monkeypatch.setattr(ui.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(shadow_module.FusionShadow, "get_active_instance", lambda: None)
    monkeypatch.setattr(hot_pool_module, "load_hot_pool_ui_state",
                        lambda *_args: (_ for _ in ()).throw(OSError("snapshot read failed")))
    dialog._hot_pool_manual_request_id = 9
    dialog._hot_pool_selection_generation = 0
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)
    dialog._finish_hot_pool_poll = lambda: ui.FusionLadderDialog._finish_hot_pool_poll(dialog)
    dialog._hot_pool_poll_pending = None
    dialog.isVisible = lambda: False

    with caplog.at_level("ERROR", logger=ui.__name__):
        ui.FusionLadderDialog._start_hot_pool_poll(
            dialog, DAY, force=True, request_id=9, request_generation=0,
        )
        ui.FusionLadderDialog._finish_hot_pool_poll(dialog)

    assert "async read failed" in caplog.text
    assert "Traceback" in caplog.text
    assert "手动刷新#9" in dialog.lbl_hp_stats.text()
    assert "刷新失败 #9" in dialog.lbl_status.text()


def test_manual_poll_empty_snapshot_reports_empty_counts(dialog):
    class FinishedThread:
        def is_alive(self):
            return False

    class Timer:
        def stop(self):
            pass

    dialog._hot_pool_poll_thread = FinishedThread()
    dialog._hot_pool_result_timer = Timer()
    dialog._hot_pool_manual_request_id = 4
    dialog._hot_pool_selection_generation = 0
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)
    dialog._hot_pool_filtered_count = lambda state: ui.FusionLadderDialog._hot_pool_filtered_count(dialog, state)
    dialog._hot_pool_poll_pending = None
    dialog.isVisible = lambda: False
    dialog._hot_pool_poll_result = {
        "request": {"day": DAY, "request_id": 4, "request_generation": 0,
                    "manual_started": 0.0},
        "snapshot": (DAY, "isolated", None, False),
    }

    ui.FusionLadderDialog._finish_hot_pool_poll(dialog)

    assert "空数据" in dialog.lbl_hp_stats.text()
    assert "候选:0" in dialog.lbl_hp_stats.text()
    assert "筛选:0" in dialog.lbl_hp_stats.text()


def test_live_manual_refresh_exposes_source_age_and_repeated_frame(dialog, caplog):
    import time

    class FinishedThread:
        def is_alive(self):
            return False

    class Timer:
        def stop(self):
            pass

    state = HotPoolState()
    state.last_valid_ts = time.time() - 30
    state.frame_diagnostics = {"event_ts": state.last_valid_ts, "source": "live_snapshot",
                               "quote_count": 8, "fresh_quote_count": 6,
                               "rejection_counts": {"missing_volume": 2},
                               "quote_contract": {"ratio_sources": {"vol_ratio": 8}}}
    state.candidates["000001"] = object()
    dialog.isVisible = lambda: False
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)

    def finish(request_id):
        dialog._hot_pool_manual_request_id = request_id
        dialog._hot_pool_selection_generation = 0
        dialog._hot_pool_poll_thread = FinishedThread()
        dialog._hot_pool_result_timer = Timer()
        dialog._hot_pool_poll_pending = None
        dialog._hot_pool_poll_result = {
            "request": {"day": DAY, "request_id": request_id, "request_generation": 0,
                        "manual_started": 0.0},
            "snapshot": (DAY, "isolated", state, True),
        }
        ui.FusionLadderDialog._finish_hot_pool_poll(dialog)

    with caplog.at_level("INFO", logger=ui.__name__):
        finish(1)
        first_text = dialog.lbl_hp_stats.text()
        finish(2)
        second_text = dialog.lbl_hp_stats.text()

    assert "首次读取" in first_text
    assert "无新帧" in second_text
    assert "log_dir=isolated" in second_text
    assert "快照报价:8/快照新鲜:6" in second_text
    assert "log_dir=isolated" in dialog.lbl_hp_stats.toolTip()
    assert "age_seconds" in caplog.text
    assert "rejection_counts={'missing_volume': 2}" in caplog.text
    assert "quote_contract={'ratio_sources': {'vol_ratio': 8}}" in caplog.text


def test_manual_poll_completion_reports_funnel_and_discards_old_day_result(dialog, caplog):
    import time

    class FinishedThread:
        def is_alive(self):
            return False

    class Timer:
        def stop(self):
            pass

    class Tabs:
        def currentIndex(self):
            return 1

    dialog._hot_pool_poll_thread = FinishedThread()
    dialog._hot_pool_result_timer = Timer()
    dialog._hot_pool_manual_request_id = 3
    dialog._hot_pool_selection_generation = 0
    dialog._hot_pool_request_is_current = lambda request: ui.FusionLadderDialog._hot_pool_request_is_current(dialog, request)
    dialog._hot_pool_filtered_count = lambda state: ui.FusionLadderDialog._hot_pool_filtered_count(dialog, state)
    dialog._hot_pool_poll_pending = None
    dialog.isVisible = lambda: True
    dialog.isMinimized = lambda: False
    dialog.tabs = Tabs()
    dialog.refresh_hot_pool = Mock()
    state = HotPoolState()
    state.frame_diagnostics = {"quote_count": 13, "fresh_quote_count": 12,
                               "event_ts": time.time() - 5, "source": "live_snapshot"}
    state.candidates["601188"] = object()
    state.seats["601188"] = StockSeatState("601188", DAY, seat="TREND_WATCH",
        last_valid_ts=time.time() - 5, evidence={"last_quote_ts": time.time() - 5})
    dialog._hot_pool_poll_result = {
        "request": {"day": DAY, "request_id": 3, "request_generation": 0,
                    "manual_started": 0.0},
        "snapshot": (DAY, "isolated", state, True),
    }

    with caplog.at_level("INFO", logger=ui.__name__):
        ui.FusionLadderDialog._finish_hot_pool_poll(dialog)

    assert dialog._hot_pool_loaded_snapshot[2] is state
    assert "快照报价:13/快照新鲜:12" in dialog.lbl_hp_stats.text()
    assert "候选:1" in dialog.lbl_hp_stats.text()
    assert "主榜:1" in dialog.lbl_hp_stats.text()
    assert "筛选:1" in dialog.lbl_hp_stats.text()
    assert "source=进程实时状态 completed" in caplog.text

    dialog.cmb_day.addItem("2026-11-06")
    dialog.cmb_day.setCurrentText("2026-11-06")
    dialog._hot_pool_manual_request_id = None
    dialog._hot_pool_selection_generation = 1
    dialog._hot_pool_poll_thread = FinishedThread()
    dialog._hot_pool_result_timer = Timer()
    dialog._hot_pool_poll_result = {
        "request": {"day": DAY, "request_id": 3, "request_generation": 0,
                    "manual_started": 1.0},
        "snapshot": (DAY, "isolated", state, True),
    }
    dialog._hot_pool_loaded_snapshot = None

    with caplog.at_level("INFO", logger=ui.__name__):
        ui.FusionLadderDialog._finish_hot_pool_poll(dialog)

    assert dialog._hot_pool_loaded_snapshot is None
    assert "discarded stale result" in caplog.text
