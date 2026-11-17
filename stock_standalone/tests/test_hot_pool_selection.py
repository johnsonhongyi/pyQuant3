"""成交估算、真实资金未知、验证限流与界面选择保持。"""
from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest

from ats.fusion.local_turnover import advance
from ats.fusion.selection_evidence import SelectionEvidence, market_records, validate_market_flow, write_snapshot
from ats.fusion.hot_pool import HotPoolState, StockSeatState
from ats.ui.hot_pool_presenter import (presentation, project, listing_days,
                                       linkage_cell, market_route_overview)


STAMP = time.mktime(time.strptime("2026-11-09 10:00:00", "%Y-%m-%d %H:%M:%S"))


def test_equal_or_older_retained_quote_fills_amount_without_replacing_newer_price():
    from ats.ui.hot_pool_retained import overlay
    pool = HotPoolState()
    stock = StockSeatState("000001", "2026-11-09", seat="TREND_WATCH", price=11, last_valid_ts=STAMP+200,
                           evidence=dict(last_quote_ts=STAMP+200))
    pool.seats[stock.code] = stock
    quote = dict(ts=STAMP+100, price=10.5, percent=1, amount_yuan=2e8,
                 source="sina_readonly_retained", trade_date=stock.trade_date)
    view = overlay(pool, {stock.code:quote})
    info = presentation(view.seats[stock.code], [], STAMP+3600)
    assert info["last_price"] == 11 and not info["fresh"]
    assert info["evidence"]["liquidity_amount_yuan"] == 2e8
    assert info["evidence"]["liquidity_asof_ts"] == STAMP+100
    assert "selection_evidence" not in stock.evidence
    assert overlay(view, {stock.code:quote}) is view
    updated = overlay(view, {stock.code:dict(quote, amount_yuan=3e8)})
    assert updated.seats[stock.code].evidence["selection_evidence"]["liquidity_amount_yuan"] == 3e8


def test_expired_funds_do_not_erase_independent_actual_turnover():
    stock=StockSeatState("000001","2026-11-09",price=10,last_valid_ts=STAMP,
        evidence=dict(last_quote_ts=STAMP,selection_evidence=dict(status="valid",source_ts=STAMP,
            net_amount_yuan=100,liquidity_amount_yuan=2e8,liquidity_source="sina_readonly_retained",liquid=True)))
    info=presentation(stock,[],STAMP+3600)
    assert info["evidence"]["status"] == "stale"
    assert info["evidence"]["net_amount_yuan"] is None
    assert info["evidence"]["liquidity_amount_yuan"] == 2e8


def test_legacy_enrichment_restores_series_evidence_and_keeps_causal_cutoff(monkeypatch):
    import numpy as np
    from ats.ui.hot_pool_enrichment import LegacyEnricher
    series = dict(ts=np.array([STAMP,STAMP+180,STAMP+360,STAMP+900]),
        close=np.array([10,11,10.5,99]), open=np.array([10,11,10.5,99]),
        volume=np.array([100,200,300,10000]), cum_vol=np.array([100,300,600,10600]))
    replay = SimpleNamespace(_slice_day=Mock(return_value=series))
    context = SimpleNamespace(ok=True, asof=lambda *_:dict(daily_turnover_evidence=dict(asof_date="2026-11-06", measured_sessions=5)))
    pool = HotPoolState()
    pool.seats["000001"] = StockSeatState("000001","2026-11-09",price=10.5,last_valid_ts=STAMP+600,
        evidence=dict(last_quote_ts=STAMP+600, historical_observation=True,
                      structure_strength=dict(stage="TREND_HOLD",score=70)))
    pool.observation_history["000001"] = [dict(trade_date="2026-11-06",score=60,last_ts=STAMP-86400,last_price=10),
        dict(trade_date="2026-11-09",score=70,last_ts=STAMP+600,last_price=10.5,stage="TREND_HOLD",strength=dict(stage="TREND_HOLD",score=70))]
    worker = LegacyEnricher()
    view = worker.enrich(pool,STAMP+1000,replay,context)
    info = presentation(view.seats["000001"],view.observation_history["000001"],STAMP+1000)
    assert info["local"]["direction_volume"] == -100
    assert info["local"]["estimated_direction_amount_yuan"] == -950
    assert info["local"]["direction_amount_yuan"] is None
    assert info["delta"] == 10 and "11-06:60.0" in info["sequence"]
    assert info["drawdown"] > 4 and info["label"].startswith("H1")
    assert "local_turnover" not in pool.seats["000001"].evidence
    worker.enrich(pool,STAMP+1000,replay,context)
    assert replay._slice_day.call_count == 1
    slot = view.seats["000001"]
    slot.seat = "TREND_WATCH"
    assert presentation(slot,view.observation_history["000001"],STAMP+1000)["label"].startswith("R ")
    from PyQt6.QtWidgets import QApplication,QComboBox,QTableWidget,QLabel
    import ats.ui.fusion_ladder_dialog as ui
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui.time, "time", lambda:STAMP+1000)
    monkeypatch.setattr(ui,"name_of",lambda _:"隔离样例")
    day,seat,pulse=QComboBox(),QComboBox(),QComboBox()
    day.addItem("2026-11-09");seat.addItem("全部在池")
    owner=SimpleNamespace(cmb_day=day,cb_hp_seat=seat,cb_hp_pulse=pulse,
        tbl_hot_pool=QTableWidget(0,29),lbl_hp_stats=QLabel(),lbl_status=QLabel(),log_dir="isolated",
        _hot_pool_loaded_snapshot=("2026-11-09","isolated",view,False),
        _start_hot_pool_poll=Mock(),_consume_hot_pool_alerts=Mock())
    ui.FusionLadderDialog.refresh_hot_pool(owner)
    assert owner.tbl_hot_pool.item(0,7).text() == "留存10.50"
    assert owner.tbl_hot_pool.item(0,18).text().startswith("R ")
    assert owner.tbl_hot_pool.item(0,21).text().startswith("估-")
    assert owner.tbl_hot_pool.item(0,25).text() == "60.0→70.0"
    assert owner.tbl_hot_pool.item(0,26).text() == "+10.00"
    assert owner.tbl_hot_pool.item(0,16).text() == "4.55%"


def test_filters_share_responsive_row_and_clear_all_constraints():
    from PyQt6.QtWidgets import QApplication,QWidget,QVBoxLayout,QComboBox,QLineEdit
    from ats.ui.responsive_flow import ResponsiveFlow
    from ats.ui.hot_pool_controls import install
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.cb_hp_seat, owner.cb_hp_pulse = QComboBox(), QComboBox()
    owner.cb_hp_seat.addItems(["全部在池","全部席位"])
    owner.cb_hp_pulse.addItem("全部板块")
    owner.ed_search = QLineEdit("000001")
    owner.refresh_hot_pool = Mock()
    layout=QVBoxLayout(owner);flow=ResponsiveFlow();layout.addLayout(flow)
    flow.addWidget(owner.cb_hp_seat);flow.addWidget(owner.cb_hp_pulse)
    install(owner,layout,lambda *_:dict(cap_only=True,query="old",min_score=90),Mock(),flow=flow)
    assert layout.count() == 1
    assert flow.heightForWidth(180) > flow.heightForWidth(2400)
    owner._reset_hot_pool_filters()
    assert owner._hp_options["quality"] == "all" and owner._hp_options["limit"] == 0
    assert owner._hp_options["min_score"] == 0 and not owner._hp_options["cap_only"]
    assert not owner._hp_options["exclude_chasing"] and owner.ed_search.text() == ""
    owner._hp_options_timer.stop();owner.close()


def test_local_amount_increment_duplicate_reset_and_gap():
    quote = dict(price=10, volume=100, amount=1000, ts=STAMP, ratio=2, source="sina_observer_readonly")
    first = advance({}, quote, STAMP)
    assert first["direction_amount_yuan"] is None  # 首次看到的全天累计额不能全部归为流入。
    second = advance(first, dict(quote, ts=STAMP+10, price=11, volume=120, amount=1210), STAMP+10)
    assert second["direction_amount_yuan"] == 210
    assert advance(second, dict(quote, price=5), STAMP) == second
    flat = advance(second, dict(quote, ts=STAMP+20, price=11, volume=130, amount=1320), STAMP+20)
    assert flat["direction_amount_yuan"] == 210
    assert flat["observed_amount_yuan"] == 320
    reset = advance(flat, dict(quote, ts=STAMP+30, volume=10, amount=100), STAMP+30)
    assert reset["direction_amount_yuan"] is None
    gap = advance(second, dict(quote, ts=STAMP+300), STAMP+300)
    assert gap["direction_amount_yuan"] is None
    tomorrow = advance(second, dict(quote, ts=STAMP+86400), STAMP+86400)
    assert tomorrow["samples"] == 0


def test_published_bars_keep_missing_amount_unknown_and_support_restart():
    local = {}
    for i in range(3):
        stamp = STAMP + i * 180
        local = advance(local, dict(ts=stamp, price=11+i, bar_open=10, bar_volume=100,
                                    volume=(i+1)*100, ratio=2), stamp)
    assert local["continuous_positive"] is True
    assert local["direction_volume"] == 300
    assert local["direction_amount_yuan"] is None
    state = HotPoolState()
    state.local_turnover_state["000001"] = local
    restored = HotPoolState.from_dict(state.to_dict())
    quote = dict(ts=STAMP+540, price=9, bar_open=10, bar_volume=200, volume=500, ratio=2)
    assert advance(local, quote, STAMP+540) == advance(restored.local_turnover_state["000001"], quote, STAMP+540)
    assert len(local["points"]) <= 6


def test_actual_direction_amount_has_priority_over_positive_direction_volume():
    local = {}
    for i in range(3):
        for seconds, price, opening, volume, amount in ((0,12,10,100,1000), (60,11,12,95,1045)):
            stamp = STAMP + i*180 + seconds
            local = advance(local, dict(ts=stamp, price=price, bar_open=opening,
                bar_volume=volume, bar_amount=amount, ratio=2), stamp)
    assert local["direction_volume"] > 0
    assert local["direction_amount_yuan"] < 0
    assert local["direction_basis"] == "observed_amount_direction"
    assert local["continuous_positive"] is False


def test_evidence_asof_stale_units_and_posthoc_never_confirm_funds(tmp_path):
    reader = SelectionEvidence()
    for i in range(3):
        stamp = STAMP + i*60
        rows = market_records([dict(f12="000001", f124=stamp, f62=(i+1)*100,
                                   f184=2, f21=7e9, f6=1.1e8)], stamp, stamp+1)
        write_snapshot(tmp_path, rows, stamp+1)
    reader.refresh(tmp_path, STAMP+61)
    assert reader.view("000001", STAMP+61)["sustained_inflow"] is None
    reader.refresh(tmp_path, STAMP+121)
    valid = reader.view("000001", STAMP+121)
    assert valid["sustained_inflow"] and valid["preferred_cap"] and valid["liquid"]
    assert reader.view("000001", STAMP+500)["net_amount_yuan"] is None
    reader.ingest(dict(code="000002", kind="posthoc", source="55188", observed_ts=STAMP,
                       available_ts=STAMP, payload=dict(net_amount_yuan=1e9)))
    assert reader.view("000002", STAMP)["status"] == "unknown"
    assert reader.view("000002", STAMP)["sustained_inflow"] is None
    wrong = dict(rows[0], code="000003", units="unknown")
    reader.ingest(wrong)
    assert reader.view("000003", STAMP+121)["status"] == "unverified_source"


def test_validation_budget_persists_failure_and_never_retries(tmp_path):
    request = Mock(side_effect=OSError("network unavailable"))
    with pytest.raises(OSError):
        validate_market_flow(["000001"], tmp_path, request, clock=lambda: STAMP)
    with pytest.raises(ValueError, match="预算"):
        validate_market_flow(["000001"], tmp_path, request, clock=lambda: STAMP+1)
    for offset in (1800, 3600):
        with pytest.raises(OSError):
            validate_market_flow(["000001"], tmp_path, request, clock=lambda: STAMP+offset)
    with pytest.raises(ValueError, match="预算"):
        validate_market_flow(["000001"], tmp_path, request, clock=lambda: STAMP+7200)
    assert request.call_count == 3
    with pytest.raises(ValueError):
        validate_market_flow(["000001"] * 0, tmp_path, request)
    assert request.call_count == 3


def test_projection_local_priority_unknown_cap_and_strict_filters():
    stock = StockSeatState(code="000001", trade_date="2026-11-09", seat="TREND_WATCH")
    stock.price, stock.last_valid_ts, stock.watch_score = 10, STAMP, 80
    stock.evidence = dict(last_quote_ts=STAMP, freshness="same_day",
        structure_strength=dict(stage="RECLAIM", qualified=True, score=80, vwap_extension_penalty=0),
        local_turnover=dict(last_ts=STAMP, continuous_positive=True, expanding=True, direction_volume=100))
    info = presentation(stock, [], STAMP)
    assert info["preferred"] and info["priority"] == 0
    assert not info["evidence"].get("sustained_inflow")
    rows, count = project([stock], {}, STAMP, dict(quality="preferred", cap_only=True))
    assert count == 0  # 缺流通市值不能以默认值通过50–100亿过滤。
    rows, count = project([stock], {}, STAMP, dict(quality="preferred", liquid_only=True))
    assert count == 0
    assert presentation(stock, [], STAMP+61)["preferred"] is False
    stock.evidence["local_turnover"]["last_ts"] = STAMP-300
    assert presentation(stock, [], STAMP)["preferred"] is False  # 报价新鲜不能把旧分钟证据升级为当前确认。


def test_table_refresh_preserves_current_column_selection_scroll_and_signals():
    from PyQt6.QtWidgets import QApplication, QTableWidget, QTableWidgetItem, QLineEdit
    from ats.ui.hot_pool_controls import preserve_table
    app = QApplication.instance() or QApplication([])
    table = QTableWidget(100, 3)
    for row in range(100):
        table.setItem(row, 1, QTableWidgetItem(f"{row:06}"))
        table.setItem(row, 2, QTableWidgetItem("source"))
    table.setCurrentCell(50, 2)
    table.verticalScrollBar().setValue(20)
    before = table.verticalScrollBar().value()
    changed = Mock()
    table.selectionModel().currentChanged.connect(changed)
    with preserve_table(table):
        table.setCurrentCell(0, 0)
        table.verticalScrollBar().setValue(0)
    assert table.currentRow() == 50 and table.currentColumn() == 2
    assert table.verticalScrollBar().value() == before
    changed.assert_not_called()
    table.close()


def test_options_autosave_opt_out_and_restore():
    from PyQt6.QtWidgets import QApplication, QWidget, QVBoxLayout, QComboBox
    from ats.ui.hot_pool_controls import install
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.cb_hp_seat, owner.cb_hp_pulse = QComboBox(), QComboBox()
    owner.cb_hp_seat.addItems(["全部在池", "全部席位"])
    owner.cb_hp_pulse.addItem("全部板块")
    owner.refresh_hot_pool = Mock()
    save = Mock()
    install(owner, QVBoxLayout(owner), lambda *_: dict(limit=30, quality="all", query="测试"), save)
    assert owner._hp_filter_widgets["limit"].value() == 30
    widgets = owner._hp_filter_widgets
    widgets["query"].setText("000001")
    owner._hp_options_timer.timeout.emit()
    assert save.call_args[0][1]["query"] == "000001"
    widgets["autosave"].setChecked(False)
    owner._hp_options_timer.timeout.emit()
    save.reset_mock()
    widgets["query"].setText("000002")
    owner._hp_options_timer.timeout.emit()
    save.assert_not_called()
    assert owner._hp_options["query"] == "000002"
    owner._hp_options_timer.stop()
    owner.close()


def test_options_pending_edit_is_flushed_on_close():
    from PyQt6.QtWidgets import QApplication, QWidget, QVBoxLayout, QComboBox
    from ats.ui.hot_pool_controls import install
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.cb_hp_seat, owner.cb_hp_pulse = QComboBox(), QComboBox()
    owner.cb_hp_seat.addItem("全部在池")
    owner.cb_hp_pulse.addItem("全部板块")
    owner.refresh_hot_pool = Mock()
    save = Mock()
    install(owner, QVBoxLayout(owner), lambda *_: {}, save)
    owner._hp_filter_widgets["limit"].setValue(25)
    owner._is_closing = True
    owner._flush_hot_pool_options()
    assert save.call_args[0][1]["limit"] == 25
    assert not owner._hp_options_timer.isActive()
    owner.refresh_hot_pool.assert_not_called()
    owner._flush_hot_pool_options()
    assert save.call_count == 1
    owner.close()


def test_refresh_interval_never_exceeds_tk(monkeypatch):
    from JohnsonUtil import commonTips as cct
    from ats.fusion.hot_pool_feed import refresh_interval
    monkeypatch.setattr(cct, "duration_sleep_time", 2)
    assert refresh_interval(True) == 2
    assert refresh_interval(False) == 2


def test_observer_quote_cache_ttl_follows_tk_interval(monkeypatch):
    import pandas as pd
    from JohnsonUtil import commonTips as cct
    import JSONData.sina_data as sina_module
    import ats.fusion.replay as replay_module
    from ats.fusion.hot_pool_feed import run_observer
    monkeypatch.setattr(cct, "duration_sleep_time", 2)
    monkeypatch.setattr(cct, "get_trade_date_status", lambda: True)
    monkeypatch.setattr(cct, "get_work_time_duration", lambda: True)
    limits = []
    class Reader:
        @property
        def all(self):
            limits.append(self.sina_limit_time)
            return pd.DataFrame()
    class Stop:
        stopped = False
        def is_set(self):
            return self.stopped
        def wait(self, delay):
            if len(limits) == 1:
                monkeypatch.setattr(cct, "duration_sleep_time", 1)
            else:
                self.stopped = True
    monkeypatch.setattr(sina_module, "Sina", lambda **_: Reader())
    monkeypatch.setattr(replay_module, "DayReplay", lambda: SimpleNamespace(cache={}))
    run_observer(SimpleNamespace(), Stop())
    assert limits == [2, 1]


def test_global_search_is_applied_before_display_limit():
    from PyQt6.QtWidgets import QApplication, QComboBox, QLineEdit
    from ats.ui.hot_pool_controls import select_rows
    app = QApplication.instance() or QApplication([])
    owner = SimpleNamespace(cb_hp_seat=QComboBox(), cb_hp_pulse=QComboBox(), ed_search=QLineEdit("sz000003"),
                            _hp_options=dict(quality="all", limit=1))
    owner.cb_hp_seat.addItem("全部在池")
    state = HotPoolState()
    for index in range(1,4):
        stock = StockSeatState(code=f"{index:06}", trade_date="2026-11-09", seat="TREND_WATCH")
        stock.price, stock.last_valid_ts, stock.watch_score = 10, STAMP, 100-index
        stock.evidence.update(last_quote_ts=STAMP, freshness="same_day")
        state.seats[stock.code] = stock
    rows, count = select_rows(owner, state, STAMP)
    assert count == 1 and rows[0].code == "000003"


def test_native_finance_requires_dated_actual_float_and_survives_restart(monkeypatch):
    import ats.fusion.finance_evidence as finance_module
    monkeypatch.setattr(finance_module, "_CACHE", {})
    from ats.fusion.finance_evidence import publish_native_finance, merge_cap
    code = "000018"
    assert publish_native_finance(code, dict(liutongguben=150000000), STAMP) is False
    assert publish_native_finance(code, dict(zongguben=7e8, updated_date=20260930), STAMP) is False
    assert publish_native_finance(code, dict(liutongguben=7e8, updated_date=20261110), STAMP) is False
    assert publish_native_finance(code, dict(liutongguben=7e8, updated_date=20260930), STAMP)
    view = merge_cap(dict(status="unknown"), code, 10, STAMP, STAMP)
    assert view["float_cap_yuan"] == 7e9 and view["preferred_cap"]
    assert view["status"] == "unknown"  # 股本证据不会把资金缺失改成有效。
    state = HotPoolState()
    stock = StockSeatState(code=code, trade_date="2026-11-09")
    stock.evidence["selection_evidence"] = view
    state.seats[code] = stock
    restored = HotPoolState.from_dict(state.to_dict())
    retained = restored.seats[code].evidence["selection_evidence"]["native_finance"]
    assert merge_cap({}, code, 11, STAMP+1, STAMP+1, retained)["float_cap_yuan"] == 7.7e9
    assert "float_cap_yuan" not in merge_cap({}, code, 10, STAMP+86401, STAMP+86401, retained)
    assert "float_cap_yuan" not in merge_cap({}, "000019", 10, STAMP, STAMP, retained)


def test_external_validation_cannot_change_seat_ranking():
    pool = HotPoolState()
    candidates = []
    for code in ("000001", "000002"):
        stock = StockSeatState(code=code, trade_date="2026-11-09")
        stock.watch_score = 80
        stock.evidence = dict(selection_priority=100 if code == "000001" else 0)
        candidates.append((stock, "isolated", 10, None))
    pool._transition_seat = Mock()
    pool._allocate_seat("TREND_WATCH", 1, STAMP, candidates)
    assert pool._transition_seat.call_args[0][0].code == "000002"


def test_view_combines_local_finance_with_ipc_quote_without_changing_state(monkeypatch):
    import ats.fusion.finance_evidence as finance
    monkeypatch.setattr(finance, "_CACHE", {})
    finance.publish_native_finance("000019", dict(liutongguben=7e8, updated_date=20260930), STAMP)
    stock = StockSeatState(code="000019", trade_date="2026-11-09", seat="TREND_WATCH")
    stock.price, stock.last_valid_ts = 10, STAMP
    stock.evidence.update(last_quote_ts=STAMP, freshness="same_day", selection_evidence=dict(status="unknown"))
    info = presentation(stock, [], STAMP)
    assert info["evidence"]["float_cap_yuan"] == 7e9
    assert info["evidence"]["status"] == "unknown"
    assert "float_cap_yuan" not in stock.evidence["selection_evidence"]


def test_55188_cache_is_posthoc_only_and_never_backdated(tmp_path):
    import pandas as pd
    from ats.fusion.posthoc_evidence import PosthocCache
    path = tmp_path / "55188.pkl"
    pd.DataFrame([dict(code="000001", theme_name="后验题材", hot_reason="涨停后上榜",
                       net_ratio=99, float_cap_yuan=7e9, amount=1e9)]).to_pickle(path)
    now = time.time() + 1
    bridge = PosthocCache()
    bridge.refresh(tmp_path / "evidence", now, path)
    reader = SelectionEvidence()
    reader.refresh(tmp_path / "evidence", now)
    view = reader.view("000001", now)
    assert view["posthoc"]["theme_name"] == "后验题材"
    assert view["posthoc_available_ts"] == now
    assert view["net_amount_yuan"] is None and view["float_cap_yuan"] is None
    assert "net_ratio" not in view["posthoc"]
    assert reader.view("000001", now-1)["posthoc"] is None
    files = list((tmp_path / "evidence").glob("*/*.json"))
    bridge.refresh(tmp_path / "evidence", now+1, path)
    assert len(list((tmp_path / "evidence").glob("*/*.json"))) == len(files)
    assert path.exists()


def test_after_close_quotes_fill_display_without_fabricating_freshness():
    import pandas as pd
    from ats.ui.hot_pool_retained import retained_rows, overlay
    now = STAMP + 6 * 3600
    raw = pd.DataFrame(dict(close=[10., 10.], llastp=[9., 9.], turnover=[2e8, 2e8],
                            ticktime=["15:00:00", "15:00:00"], dt=["2026-11-09", "2026-11-06"]),
                       index=["000001", "000002"])
    rows = retained_rows(raw, "2026-11-09", now)
    assert set(rows) == {"000001"}
    assert retained_rows(raw.drop(columns="dt"), "2026-11-09", now) == {}
    pool = HotPoolState()
    pool.seats["000001"] = StockSeatState(code="000001", trade_date="2026-11-09", seat="NONE",
        evidence=dict(freshness="awaiting_quote", historical_observation=True))
    snapshot = overlay(pool, rows)
    assert snapshot is not pool
    assert "retained_quote" not in pool.seats["000001"].evidence
    stock = snapshot.seats["000001"]
    info = presentation(stock, [], now)
    assert info["last_price"] == 10 and not info["fresh"]
    assert stock.first_observed_ts == stock.last_valid_ts == 0
    assert stock.evidence["selection_evidence"]["liquid"] is True
    assert stock.evidence["selection_evidence"]["status"] == "unknown"
    assert snapshot.events_log == snapshot.alerts_log == []
    assert overlay(snapshot, rows) is snapshot


def test_after_close_reader_does_not_poll_network_repeatedly(monkeypatch):
    import pandas as pd
    import JSONData.sina_data as sina_module
    import ats.ui.hot_pool_retained as retained
    retained._CACHE.clear()
    source = Mock(return_value=SimpleNamespace(all=pd.DataFrame()))
    monkeypatch.setattr(sina_module, "Sina", source)
    retained.load_retained("2026-11-09", STAMP)
    retained.load_retained("2026-11-09", STAMP+1)
    assert source.call_count == 1
    from JohnsonUtil import commonTips as cct
    assert source.return_value.sina_limit_time <= cct.duration_sleep_time
    retained.load_retained("2026-11-09", STAMP+60, force=True)
    assert source.call_count == 2
    retained.load_retained("2026-11-09", STAMP+120)
    assert source.call_count == 3  # 失败不能把自动补齐永久锁死到次日。
    retained._CACHE.clear()


def test_real_refresh_retains_stock_focus_and_skips_unchanged_rows(monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QTableWidget, QComboBox, QLabel, QLineEdit
    import ats.ui.fusion_ladder_dialog as ui
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui.time, "time", lambda: STAMP+10)
    monkeypatch.setattr(ui, "name_of", lambda code: "样例" + code)
    day, seat, pulse = QComboBox(), QComboBox(), QComboBox()
    day.addItem("2026-11-09")
    seat.addItem("全部在池")
    table = QTableWidget(0, 33)
    table.setSortingEnabled(True)
    table.sortItems(5, Qt.SortOrder.DescendingOrder)
    state = HotPoolState()
    state.current_trade_date = "2026-11-09"
    state.last_valid_ts = STAMP
    state.history_diagnostics = dict(status="complete", days=["2026-11-09"])
    for code, score in (("000001", 80), ("000002", 70)):
        stock = StockSeatState(code=code, trade_date=state.current_trade_date, seat="TREND_WATCH")
        stock.price, stock.last_valid_ts, stock.watch_score = 10, STAMP, score
        stock.evidence = dict(last_quote_ts=STAMP, freshness="same_day",
            structure_strength=dict(stage="RECLAIM", score=score, qualified=True, vwap_extension_penalty=0))
        state.seats[code] = stock
    owner = SimpleNamespace(cmb_day=day, cb_hp_seat=seat, cb_hp_pulse=pulse, tbl_hot_pool=table,
        lbl_hp_stats=QLabel(), lbl_status=QLabel(), status_details=QLineEdit(), log_dir="isolated",
        _hot_pool_loaded_snapshot=("2026-11-09", "isolated", state, False),
        _start_hot_pool_poll=Mock(), _consume_hot_pool_alerts=Mock())
    ui.FusionLadderDialog.refresh_hot_pool(owner)
    cell = table.item(0, 14)
    ui.FusionLadderDialog.refresh_hot_pool(owner)
    assert table.item(0, 14) is cell
    table.setCurrentCell(1, 14)
    selected = table.item(table.currentRow(), 1).text()
    changed = Mock()
    table.selectionModel().currentChanged.connect(changed)
    stock = state.seats[selected]
    stock.watch_score = 95
    stock.evidence["structure_strength"]["score"] = 95
    stock.last_valid_ts = state.last_valid_ts = STAMP+10
    stock.evidence["last_quote_ts"] = STAMP+10
    ui.FusionLadderDialog.refresh_hot_pool(owner)
    assert table.item(table.currentRow(), 1).text() == selected
    assert table.currentColumn() == 14
    changed.assert_not_called()
    assert "数据:" in owner.status_details.text()
    assert table.item(table.currentRow(), 19).text() == "10.00"
    assert table.item(table.currentRow(), 22).text() == "未知/过期"
    assert table.item(table.currentRow(), 29).text() == "1/1日"
    assert table.item(table.currentRow(), 32).text() == "无可用本地记录"
    table.close()


def test_listing_days_count_nonconsecutive_appearances_and_date_range():
    from ats.fusion.hot_pool_history import merge_day
    days = [f"2026-11-0{n}" for n in range(3, 8)]
    history = [dict(trade_date=days[0], listed=True), dict(trade_date=days[1], qualified=False),
               dict(trade_date=days[2], signals={"gradient": {"first_ts": 1}}),
               dict(trade_date=days[3], qualified=False)]
    summary = listing_days(history, days, days[4])
    assert summary["count"] == 2
    assert summary["days"] == [days[0], days[2]]
    assert summary["window_days"] == 5 and summary["period_known"] is True
    assert listing_days([], days, days[4], current_listed=True)["count"] == 1
    assert listing_days([], [], days[4])["count"] is None
    prior_first_seen = time.mktime(time.strptime("2026-11-06 10:00:00", "%Y-%m-%d %H:%M:%S"))
    stale_first_seen = [dict(trade_date=days[4], first_observed_ts=prior_first_seen)]
    assert listing_days(stale_first_seen, [days[4]], days[4])["count"] == 0
    same_day_first_seen = time.mktime(time.strptime(days[4] + " 10:00:00", "%Y-%m-%d %H:%M:%S"))
    assert listing_days([dict(trade_date=days[4], first_observed_ts=same_day_first_seen)],
                        [days[4]], days[4])["count"] == 1

    base = dict(trade_date=days[0], first_ts=1, last_ts=1, source="test", peak_score=1,
                supported_buckets=[], supported_bars=0, changes=[], sources=["test"], signals={},
                first_qualified_ts=0, listed=True)
    merged = merge_day(base, dict(base, last_ts=2, listed=False))
    assert merged["listed"] is True


def test_ats_linkage_distinguishes_no_hit_from_stale_snapshot():
    fresh = dict(alpha=dict(status="fresh", expected_codes={"000001"}, stale_codes=set(),
                            rows={}, details={}, label="龙头突击"),
                 ladder=dict(status="fresh", scanned_codes={"000001"}, stale_codes=set(),
                             rows={}, details={}, label="天梯"))
    stale = dict(alpha=dict(status="stale", rows={}, details={}, label="龙头突击"),
                 ladder=dict(status="unavailable", rows={}, details={}, label="天梯"))
    assert linkage_cell(fresh, "alpha", "000001")[0] == "未知/过期"
    assert linkage_cell(fresh, "ladder", "000001")[0] == "未入当日榜"
    assert linkage_cell(stale, "alpha", "000001")[0] == "未知/过期"
    assert linkage_cell(stale, "ladder", "000001")[0] == "未接入"
    not_scanned = dict(alpha=dict(status="fresh", expected_codes={"000002"}, stale_codes=set(),
                                  rows={}, details={}, label="龙头突击"))
    assert linkage_cell(not_scanned, "alpha", "000001")[0] == "未纳入突击扫描"


def test_ladder_source_time_comes_from_input_frame_not_scan_time():
    import pandas as pd
    from ats.limit_up_engine import _frame_quote_source_ts, _frame_scan_codes

    frame = pd.DataFrame({"percent": [1.0, 2.0]}, index=["000001", "600000"])
    frame.attrs["_ats_queued_ns"] = time.monotonic_ns()
    source_ts = _frame_quote_source_ts(frame)
    assert 0 <= time.time() - source_ts < 2
    assert _frame_scan_codes(frame) == {"000001", "600000"}


def test_tdx_cached_quote_retains_original_source_time_without_new_mapping_key():
    from ats.tdx_realtime_fetcher import SourceTimedQuote, _quote_source_ts

    observed = time.time() - 300
    quote = SourceTimedQuote(dict(code="000001", price=10.0), observed)
    assert quote.source_ts == observed
    assert _quote_source_ts({"server_ts": observed}, time.time()) == observed
    assert "source_ts" not in quote and "_quote_observed_ts" not in quote


def test_ats_linkage_reads_fresh_engine_caches_and_rejects_expired(monkeypatch):
    import sys
    import threading
    now = time.mktime(time.strptime("2026-11-10 10:00:00", "%Y-%m-%d %H:%M:%S"))
    alpha_engine = SimpleNamespace(
        get_latest_results_snapshot=lambda: ([dict(code="000001", sector="测试板块",
            buy_type="领涨突破", alpha_score=92, quote_ts=now-10)], now-10, ["000001"]))
    ladder_engine = SimpleNamespace(_cache_lock=threading.Lock(), _last_scan_time=now-10,
        _last_scan_input_ts=now-10, _current_live_scan_codes={"000001"},
        _current_live_records=[dict(code="000001", consecutive_boards=2, is_limit_up=True, quote_ts=now-10)])
    monkeypatch.setitem(sys.modules, "ats.hot_sector_engine",
        SimpleNamespace(HotSectorEngine=SimpleNamespace(_instance=alpha_engine)))
    monkeypatch.setitem(sys.modules, "ats.limit_up_engine",
        SimpleNamespace(LimitUpEngine=SimpleNamespace(_instance=ladder_engine)))
    monkeypatch.setitem(sys.modules, "ats.tdx_realtime_fetcher",
        SimpleNamespace(is_tdx_trading_allowed=lambda: (True, "测试时段", {})))

    from ats.ui.hot_pool_presenter import ats_linkage_snapshot
    snapshot = ats_linkage_snapshot(now, "2026-11-10")
    assert linkage_cell(snapshot, "alpha", "000001")[0] == "第1位·领涨突破"
    assert linkage_cell(snapshot, "ladder", "000001")[0] == "2板·封板"

    alpha_engine.get_latest_results_snapshot = lambda: (
        [dict(code="000001", sector="测试板块", buy_type="领涨突破", alpha_score=92, quote_ts=now-121)],
        now-10, ["000001"])
    stale_quotes = ats_linkage_snapshot(now, "2026-11-10")
    assert linkage_cell(stale_quotes, "alpha", "000001")[0] == "未知/过期"

    monkeypatch.setitem(sys.modules, "ats.tdx_realtime_fetcher",
        SimpleNamespace(is_tdx_trading_allowed=lambda: (False, "盘后", {})))
    closed_session = ats_linkage_snapshot(now, "2026-11-10")
    assert linkage_cell(closed_session, "alpha", "000001")[0] == "未知/过期"

    historical = ats_linkage_snapshot(now, "2026-11-09")
    assert linkage_cell(historical, "alpha", "000001")[0] == "历史日期未关联"


def test_market_route_summary_names_confirmed_sector_and_fresh_leader():
    from ats.fusion.hot_pool import SectorPulse

    now = time.mktime(time.strptime("2026-11-10 10:00:00", "%Y-%m-%d %H:%M:%S"))
    key = "industry:测试板块"
    pulse = SectorPulse(sector_key=key, sector_type="industry", sector_name="测试板块",
        first_pulse_ts=now-30, last_pulse_ts=now, total_member_count=10, valid_count=8,
        active_count=4, coverage_ratio=0.8, sector_alpha_pct=1.2, state="SUSTAINED",
        asof_ts=now, trade_date="2026-11-10", freshness="same_day")
    leader = SimpleNamespace(code="000001", seat="CORE_LEADER", primary_sector=key, watch_score=90,
        last_valid_ts=now, evidence=dict(last_quote_ts=now, freshness="same_day",
                                         selection_evidence={"funds_status":"unknown"}))
    state = SimpleNamespace(current_trade_date="2026-11-10", last_valid_ts=now,
        sector_engine=SimpleNamespace(pulses={key:pulse}), seats={leader.code:leader})

    text, tip = market_route_overview(state, now, {leader.code:"测试龙头"})
    assert "测试板块" in text and "测试龙头" in text and "非真实资金净额" in text
    assert "覆盖率" in tip and "真实供应商净流入" in tip

    stale_text, _ = market_route_overview(state, now+61, {leader.code:"测试龙头"})
    assert "已过期" in stale_text and "测试板块" in stale_text


def test_dropdown_facet_counts_and_quick_signal_multiselect():
    from PyQt6.QtWidgets import QApplication, QWidget, QVBoxLayout, QComboBox
    from ats.fusion.hot_pool import HotPoolState, StockSeatState
    from ats.ui.hot_pool_controls import evaluate_projection, install, update_facet_counts

    app = QApplication.instance() or QApplication([])
    now = STAMP
    day = "2026-11-09"
    state = HotPoolState()
    state.current_trade_date = day
    state.last_valid_ts = now

    s1 = StockSeatState(code="000001", trade_date=day, seat="CORE_LEADER")
    s1.price, s1.last_valid_ts, s1.watch_score = 10.5, now, 92.0
    s1.primary_sector = "industry:半导体"
    s1.is_above_10v, s1.ref_10v = True, 10.1
    s1.evidence = dict(
        last_quote_ts=now, freshness="same_day",
        structure_strength=dict(stage="BREAKOUT", qualified=True, score=92.0, vwap_extension_penalty=0.0,
                                open_low_vwap_confirmed=True),
        local_turnover=dict(last_ts=now, continuous_positive=True, expanding=True, direction_volume=100),
        daily_open_low=dict(status="ok", trade_date=day, total_k=5, window=5, bullish_days=2, prev1_bullish=True),
        selection_evidence=dict(status="valid", funds_status="valid", sustained_inflow=True, source_ts=now),
    )

    s2 = StockSeatState(code="000002", trade_date=day, seat="TREND_WATCH")
    s2.price, s2.last_valid_ts, s2.watch_score = 12.0, now, 80.0
    s2.primary_sector = "industry:软件"
    s2.is_above_10v, s2.ref_10v = False, 12.5
    s2.evidence = dict(
        last_quote_ts=now, freshness="same_day",
        structure_strength=dict(stage="RECLAIM", qualified=True, score=80.0, vwap_extension_penalty=0.0,
                                open_low_vwap_confirmed=False),
        local_turnover=dict(last_ts=now, continuous_positive=False, expanding=False),
        daily_open_low=dict(status="ok", trade_date=day, total_k=5, window=5, bullish_days=1, prev1_bullish=True),
        selection_evidence=dict(status="unknown"),
    )

    s3 = StockSeatState(code="000003", trade_date=day, seat="EVICTED")
    s3.price, s3.last_valid_ts, s3.watch_score = 8.0, now - 3600, 65.0
    s3.primary_sector = "industry:半导体"
    s3.evidence = dict(last_quote_ts=now - 3600, freshness="stale")
    state.observation_history["000003"] = [{
        "trade_date": day, "last_ts": now - 3600, "last_price": 8.0, "score": 65.0,
        "stage": "TREND_HOLD", "open_low_intraday_confirmed": True,
        "open_low_by_quality": {"verified:v2:live": {"confirmed": True, "close_held": True}},
        "strength": {"stage": "TREND_HOLD", "score": 65.0, "ref_10v": 7.8,
                     "local_turnover": {"last_ts": now - 3600, "continuous_positive": True}},
    }]

    state.seats = {"000001": s1, "000002": s2, "000003": s3}

    owner = QWidget()
    owner._hp_names = {"000001": "平安银行", "000002": "万科A", "000003": "国农科技"}
    owner.cb_hp_seat = QComboBox()
    owner.cb_hp_seat.addItems([
        "全部在池 (核心+趋势+底部+候补跟踪)",
        "全部席位 (含淘汰)",
        "👑 核心领涨席",
        "📈 10V 趋势观察席",
        "🌱 底部潜伏观察席",
        "🔎 候补持续跟踪",
        "📉 降级/淘汰记录席",
    ])
    owner.cb_hp_pulse = QComboBox()
    owner.cb_hp_pulse.addItem("全部板块脉冲", None)
    owner.refresh_hot_pool = Mock()
    saved_calls = []
    install(owner, QVBoxLayout(owner), lambda *_: {"seat": 1, "limit": 0}, lambda k, v: saved_calls.append(dict(v)))

    rows, total, facets = evaluate_projection(owner, state, now, False)
    update_facet_counts(owner, facets)
    assert total == 3
    assert facets["seat_counts"] == [2, 3, 1, 1, 0, 0, 1]
    assert facets["quality_counts"] == {"repair": 2, "fresh": 2, "preferred": 1, "history": 1, "all": 3}
    assert facets["pulse_counts"]["industry:半导体"] == 2
    assert facets["quick_counts"]["turnover_confirm"] == 1
    assert facets["quick_counts"]["open_low"] == 2
    assert facets["quick_counts"]["daily_open_low"] == 2
    assert facets["quick_counts"]["real_flow"] == 1
    assert "(2)" in owner.cb_hp_seat.itemText(0)
    assert "(1)" in owner.cb_hp_seat.itemText(2)
    assert owner._hp_filter_widgets["quality"].itemText(2) == "成交承接优选 (1)"
    assert owner._hp_quick_buttons["turnover_confirm"].text() == "量价承接 1"

    # 单选 real_flow -> 仅剩 000001
    owner._hp_quick_buttons["real_flow"].click()
    rows, total, _ = evaluate_projection(owner, state, now, False)
    assert [st.code for st, _ in rows] == ["000001"] and total == 1

    # 多选 daily_open_low -> 并集恢复到 000001 + 000002
    owner._hp_quick_buttons["daily_open_low"].click()
    rows, total, _ = evaluate_projection(owner, state, now, False)
    assert [st.code for st, _ in rows] == ["000001", "000002"] and total == 2

    # 再次点击相同按钮取消，全部取消后恢复全量 3 只
    owner._hp_quick_buttons["real_flow"].click()
    rows, total, _ = evaluate_projection(owner, state, now, False)
    assert [st.code for st, _ in rows] == ["000001", "000002"] and total == 2
    owner._hp_quick_buttons["daily_open_low"].click()
    rows, total, _ = evaluate_projection(owner, state, now, False)
    assert total == 3 and owner._hp_options["quick_signals"] == []

    # 选定后点击清空筛选也全部恢复
    owner._hp_quick_buttons["open_low"].click()
    assert owner._hp_options["quick_signals"] == ["open_low"]
    owner._reset_hot_pool_filters()
    assert owner._hp_options["quick_signals"] == []
    assert not any(btn.isChecked() for btn in owner._hp_quick_buttons.values())
    owner._hp_options_timer.stop()
    owner.close()


def test_refresh_hot_pool_populates_pulse_seat_quality_and_quick_counts():
    from PyQt6.QtWidgets import QApplication, QComboBox, QLabel, QTableWidget, QVBoxLayout, QWidget
    from ats.fusion.hot_pool import HotPoolState, SectorPulse, StockSeatState
    from ats.ui import fusion_ladder_dialog as ui
    from ats.ui.hot_pool_controls import install

    app = QApplication.instance() or QApplication([])
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    state = HotPoolState()
    state.current_trade_date = day
    state.last_valid_ts = now
    key = "industry:测试板块"
    state.sector_engine.pulses[key] = SectorPulse(
        sector_key=key, sector_type="industry", sector_name="测试板块",
        first_pulse_ts=now - 30, last_pulse_ts=now, total_member_count=10, valid_count=8,
        active_count=4, coverage_ratio=0.8, sector_alpha_pct=1.2, state="SUSTAINED",
        asof_ts=now, trade_date=day, freshness="same_day",
    )
    st = StockSeatState(code="000001", trade_date=day, seat="TREND_WATCH")
    st.price, st.last_valid_ts, st.watch_score = 10.2, now, 85.0
    st.primary_sector = key
    st.evidence = dict(
        last_quote_ts=now, freshness="same_day",
        structure_strength=dict(stage="RECLAIM", qualified=True, score=85.0, vwap_extension_penalty=0.0),
        local_turnover=dict(last_ts=now, continuous_positive=True, expanding=True, direction_volume=100),
    )
    day_cb = QComboBox()
    day_cb.addItem(day)
    owner = QWidget()
    owner.cmb_day = day_cb
    owner.cb_hp_seat = QComboBox()
    owner.cb_hp_seat.addItems(["全部在池 (核心+趋势+底部+候补跟踪)", "全部席位 (含淘汰)"])
    owner.cb_hp_pulse = QComboBox()
    owner.cb_hp_pulse.addItem("全部板块脉冲", None)
    owner.tbl_hot_pool = QTableWidget(0, 33)
    owner.lbl_hp_stats = QLabel()
    owner.lbl_status = QLabel()
    owner.lbl_hp_overview = QLabel()
    owner.log_dir = "isolated"
    owner._hot_pool_loaded_snapshot = (day, "isolated", state, False)
    owner._start_hot_pool_poll = Mock()
    owner._consume_hot_pool_alerts = Mock()
    owner.refresh_hot_pool = lambda: ui.FusionLadderDialog.refresh_hot_pool(owner)
    install(owner, QVBoxLayout(owner), lambda *_: {"limit": 60, "pulse": key}, Mock())
    ui.FusionLadderDialog.refresh_hot_pool(owner)
    assert not getattr(owner, "_hp_pulse_initialized", False)
    assert owner._hp_options["pulse"] == key
    state.seats["000001"] = st
    ui.FusionLadderDialog.refresh_hot_pool(owner)
    assert owner.cb_hp_pulse.currentData() == key

    assert "全部板块脉冲 (1)" == owner.cb_hp_pulse.itemText(0)
    assert "测试板块 · 1只" in owner.cb_hp_pulse.itemText(1)
    assert owner._hp_quick_buttons["turnover_confirm"].text() == "量价承接 1"
    assert owner.cb_hp_seat.itemText(0).endswith("(1)")
    assert owner._hp_filter_widgets["quality"].itemText(2) == "成交承接优选 (1)"

    # 板块从已确认列表消失时，本帧表格、控件和保存值共同回到全部。
    owner.cb_hp_pulse.setCurrentIndex(1)
    owner._hp_options["pulse"] = key
    state.sector_engine.pulses.clear()
    ui.FusionLadderDialog.refresh_hot_pool(owner)
    assert owner.cb_hp_pulse.currentData() is None
    assert owner._hp_options["pulse"] is None
    assert "筛选1/展示1" in owner.lbl_hp_stats.text()
    assert owner.tbl_hot_pool.rowCount() == 1
    owner._hp_options_timer.stop()
    owner.close()


def test_quick_signals_reject_intraday_stale_and_respect_actual_10v_price():
    from datetime import datetime
    from types import SimpleNamespace
    from ats.ui.hot_pool_presenter import quick_signal_hits

    now = datetime(2026, 11, 17, 10, 30).timestamp()
    stock = SimpleNamespace(evidence={}, price=9.97, ref_10v=10.0, is_above_10v=True)
    info = dict(now=now, fresh=False, local_current=False,
                local={"continuous_positive": True, "last_ts": now - 3600},
                strength={"open_low_vwap_confirmed": True}, evidence={})
    hits = quick_signal_hits(stock, info)
    assert not hits.intersection({"turnover_confirm", "open_low", "above_10v"})
    info.update(fresh=True, local_current=True)
    hits = quick_signal_hits(stock, info)
    assert "turnover_confirm" in hits and "open_low" in hits
    assert "above_10v" not in hits
    stock.price = 10.0
    assert "above_10v" in quick_signal_hits(stock, info)
    info.update(now=datetime(2026, 11, 17, 16, 0).timestamp(), fresh=False, local_current=False)
    assert "turnover_confirm" in quick_signal_hits(stock, info)
    trusted = {"open_low_intraday_confirmed": True,
               "open_low_by_quality": {"verified:v2:live": {"confirmed": True}}}
    assert "open_low" in quick_signal_hits(stock, info, [trusted])
    info.update(fresh=True, now=now, evidence={"status": "valid", "funds_status": "valid", "source_ts": now + 1})
    assert "real_flow" not in quick_signal_hits(stock, info)
    info["evidence"]["source_ts"] = now
    assert "real_flow" in quick_signal_hits(stock, info)
    info.update(fresh=False, observed_ts=now)
    historical = {"last_ts": now - 60, "last_price": 11, "strength": {"ref_10v": 10}}
    assert "above_10v" not in quick_signal_hits(stock, info, [historical])


def test_empty_facets_clear_seat_counts_and_pager_controls():
    from PyQt6.QtWidgets import QApplication, QWidget, QComboBox
    from ats.ui.hot_pool_controls import update_facet_counts, install_pager, update_pager

    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.cb_hp_seat = QComboBox()
    owner.cb_hp_seat.addItem("全部席位")
    update_facet_counts(owner, {"seat_counts": [3]})
    update_facet_counts(owner, {})
    assert owner.cb_hp_seat.itemText(0).endswith("(0)")
    owner.refresh_hot_pool = Mock()
    pager = install_pager(owner)
    owner._hp_page_count = 3
    update_pager(owner, 0, 3)
    next_btn, page, home = owner._hp_pager
    assert not home.isEnabled() and next_btn.isEnabled()
    assert page.currentText() == "1 / 3"
    next_btn.click()
    assert owner._hp_page == 1 and owner.refresh_hot_pool.call_count == 1
    update_pager(owner, 1, 3)
    page.setCurrentIndex(2)
    assert owner._hp_page == 2
    update_pager(owner, 2, 3)
    assert page.currentText() == "3 / 3"
    assert not next_btn.isEnabled() and home.isEnabled()
    home.click()
    assert owner._hp_page == 0
    pager.close()
    owner.close()


def test_projection_pages_and_unavailable_saved_pulse():
    from PyQt6.QtWidgets import QApplication, QWidget, QComboBox
    from ats.fusion.hot_pool import HotPoolState, StockSeatState
    from ats.ui.hot_pool_controls import evaluate_projection

    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.cb_hp_seat = QComboBox()
    owner.cb_hp_seat.addItem("全部席位")
    owner.cb_hp_pulse = QComboBox()
    owner.cb_hp_pulse.addItem("全部板块脉冲", None)
    owner._hp_options = {"limit": 2, "sort": "score", "quality": "all", "pulse": "missing"}
    owner._hp_page = 0
    state = HotPoolState()
    state.current_trade_date = "2026-11-17"
    for number in range(5):
        stock = StockSeatState(code=f"{number + 1:06d}", trade_date=state.current_trade_date, seat="CORE_LEADER")
        stock.last_valid_ts = STAMP
        stock.watch_score = 100 - number
        stock.evidence = {"last_quote_ts": STAMP, "freshness": "same_day"}
        state.seats[stock.code] = stock
    first, total, _ = evaluate_projection(owner, state, STAMP, False)
    owner._hp_page = 1
    second, _, _ = evaluate_projection(owner, state, STAMP, False)
    owner._hp_page = 99
    last, _, _ = evaluate_projection(owner, state, STAMP, False)
    assert total == 5 and owner._hp_page_count == 3 and owner._hp_page == 2
    assert [s.code for s, _ in first] == ["000001", "000002"]
    assert [s.code for s, _ in second] == ["000003", "000004"]
    assert [s.code for s, _ in last] == ["000005"]
    owner.close()


def test_cleared_quick_filter_can_be_saved_after_locate():
    from PyQt6.QtWidgets import QApplication, QWidget, QVBoxLayout, QComboBox
    from ats.ui.hot_pool_controls import install

    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.cb_hp_seat = QComboBox()
    owner.cb_hp_seat.addItem("全部席位")
    owner.cb_hp_pulse = QComboBox()
    owner.cb_hp_pulse.addItem("全部板块脉冲", None)
    owner.refresh_hot_pool = Mock()
    saves = []
    install(owner, QVBoxLayout(owner), lambda *_: {"quick_signals": ["open_low"]},
            lambda key, value: saves.append(value))
    assert owner._clear_quick_signals(refresh=False)
    owner._save_hot_pool_options()
    assert saves[-1]["quick_signals"] == []
    owner._hp_options_timer.stop()
    owner.close()
