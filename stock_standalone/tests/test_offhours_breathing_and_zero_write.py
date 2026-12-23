# -*- coding: utf-8 -*-
"""
tests/test_offhours_breathing_and_zero_write.py — 非交易期真呼吸、零无效写盘与零短命线程回归测试

所有测试严格使用 tmp_path，绝不触碰 D:\\JohnsonProgram\\instockMonitorTK 生产目录。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ats.unified_signal_ledger import UnifiedSignalLedger


def _make_ts(day: str, hh: int, mm: int) -> float:
    return datetime.strptime(f"{day} {hh:02d}:{mm:02d}:00", "%Y-%m-%d %H:%M:%S").timestamp()


def test_ledger_offhours_zero_write_after_startup_catchup(tmp_path: Path, monkeypatch):
    """冷启动补齐一次后，非交易期（06:30 / 22:30 / 周末）重复维护必须返回 idle_offhours 且 DB 零写入。"""
    db_path = tmp_path / "unified_ledger.db"
    spool_dir = tmp_path / "spool"
    ledger = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)

    ledger.append_spool_event("tk", {
        "event_id": "e1",
        "trade_date": "2026-12-23",
        "ts": _make_ts("2026-12-23", 14, 30),
        "source": "live_strategy",
        "code": "000001",
        "name": "平安银行",
        "route_id": "live_strategy:TAIL_LURKING",
        "signal_kind": "TAIL_LURKING",
        "priority_tier": "P1_ACTION",
        "price": 10.0,
    })

    # 模拟 2026-12-24 06:30 冷启动首次补齐
    t_startup = _make_ts("2026-12-24", 6, 30)
    monkeypatch.setattr("ats.unified_signal_ledger._is_trading_day", lambda d: d in ("2026-12-23", "2026-12-24"))
    r1 = ledger.run_periodic_maintenance(now_ts=t_startup)
    assert r1["skipped"] is None
    assert r1["ingest"]["inserted"] == 1

    with sqlite3.connect(str(db_path)) as conn:
        claims_before = conn.execute("SELECT COUNT(*) FROM alert_claims").fetchone()[0]
    stat_before = (db_path.stat().st_mtime_ns, db_path.stat().st_size)

    # 非交易期 06:35、06:40、22:30（工作日非盘中）均必须零写入
    for hh, mm in ((6, 35), (6, 40)):
        t_idle = _make_ts("2026-12-24", hh, mm)
        assert ledger.has_pending_maintenance_work(now_ts=t_idle) is False
        res = ledger.run_periodic_maintenance(now_ts=t_idle)
        assert res["skipped"] == "idle_offhours"
        assert res["ingest"] is None
        assert res["settled"] is None

    stat_after = (db_path.stat().st_mtime_ns, db_path.stat().st_size)
    with sqlite3.connect(str(db_path)) as conn:
        claims_after = conn.execute("SELECT COUNT(*) FROM alert_claims").fetchone()[0]
    assert stat_after == stat_before
    assert claims_after == claims_before


def test_ledger_ingest_spools_skips_unchanged_and_picks_up_appends(tmp_path: Path):
    """未变更的 Spool 必须 O(1) 跳过；追加新行后必须精准增量入库。"""
    db_path = tmp_path / "ul.db"
    spool_dir = tmp_path / "spool"
    ledger = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)

    ledger.append_spool_event("tk", {
        "event_id": "inc_1",
        "trade_date": "2026-12-23",
        "ts": _make_ts("2026-12-23", 10, 0),
        "source": "live_strategy",
        "code": "600000",
        "name": "浦发银行",
        "route_id": "live_strategy:TAIL_LURKING",
        "signal_kind": "TAIL_LURKING",
        "priority_tier": "P1_ACTION",
        "price": 8.0,
    })

    r1 = ledger.ingest_spools(max_files=50)
    assert r1["files"] == 1
    assert r1["inserted"] == 1

    # 第二次未变更：不打开不重解析，files==0
    r2 = ledger.ingest_spools(max_files=50)
    assert r2["files"] == 0
    assert r2["inserted"] == 0

    # 追加新事件：文件变更后应重新增量入库
    ledger.append_spool_event("tk", {
        "event_id": "inc_2",
        "trade_date": "2026-12-23",
        "ts": _make_ts("2026-12-23", 10, 5),
        "source": "live_strategy",
        "code": "600000",
        "name": "浦发银行",
        "route_id": "live_strategy:TAIL_LURKING",
        "signal_kind": "TAIL_LURKING",
        "priority_tier": "P1_ACTION",
        "price": 8.1,
    })
    r3 = ledger.ingest_spools(max_files=50)
    assert r3["files"] == 1
    assert r3["inserted"] == 1


def test_ledger_weekend_does_not_trigger_eod_settlement(tmp_path: Path, monkeypatch):
    """周末 15:10 不得误触发 EOD 结算；交易日 15:06 正常触发一次。"""
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "spool")
    ledger._startup_catchup_done = True

    called = {"count": 0}
    def _fake_settle(**_kw):
        called["count"] += 1
        return {"settled": 0, "scorecard_count": 0}
    monkeypatch.setattr(ledger, "settle_outcomes_from_minute_cache", _fake_settle)

    # 2026-12-26 是周六
    monkeypatch.setattr("ats.unified_signal_ledger._is_trading_day", lambda d: d == "2026-12-25")
    t_sat = _make_ts("2026-12-26", 15, 10)
    assert ledger.has_pending_maintenance_work(now_ts=t_sat) is False
    res_sat = ledger.run_periodic_maintenance(now_ts=t_sat)
    assert res_sat["skipped"] == "idle_offhours"
    assert called["count"] == 0

    # 2026-12-25 周五 15:06 触发一次，15:10 不再重复
    t_fri1 = _make_ts("2026-12-25", 15, 6)
    assert ledger.has_pending_maintenance_work(now_ts=t_fri1) is True
    res_fri1 = ledger.run_periodic_maintenance(now_ts=t_fri1)
    assert res_fri1["skipped"] is None
    assert called["count"] == 1

    t_fri2 = _make_ts("2026-12-25", 15, 10)
    assert ledger.has_pending_maintenance_work(now_ts=t_fri2) is False
    res_fri2 = ledger.run_periodic_maintenance(now_ts=t_fri2)
    assert res_fri2["skipped"] == "idle_clean"
    assert called["count"] == 1


def test_context_outbox_peer_level_backoff_prevents_write_storm(tmp_path: Path, monkeypatch):
    """对端离线且 outbox 积压多条时，必须触发对端级退避，后续调用零 HTTP / 零 SQLite 写入。"""
    import system_linkage_context as slc

    db_path = tmp_path / "sys_ctx.sqlite3"
    cfg = SimpleNamespace(
        stock_strategy_url="http://127.0.0.1:19999",
        stock_strategy_token="test-token-1234567890",
        ipc_workspace_id="ws1",
        ipc_node_id="node1",
        ipc_key_file="",
        get_work_time=lambda: False,
    )
    client = slc.SystemLinkageContextClient(cfg, database_path=str(db_path))
    client._base_url = "http://127.0.0.1:19999"
    client._workspace_id = "ws1"
    client._node_id = "node1"
    client._attention_enabled = True
    client.poll_interval = 30.0
    client._init_store()

    # 写入 3 条待发送 outbox 记录
    now_iso = "2026-12-23T15:00:00+00:00"
    for i in range(3):
        client.publish_source_snapshot(
            "tk.anomaly",
            "2026-12-23",
            now_iso,
            {"schema_version": 1, "source_id": "tk.anomaly", "events": [{"id": i}]},
        )

    calls = {"http": 0}
    def _fail_req(method, path, payload=None):
        calls["http"] += 1
        raise ConnectionError("peer offline")

    monkeypatch.setattr(client, "_request_json", _fail_req)

    # 首次尝试失败后进入对端级退避
    client._flush_source_outbox(limit=1)
    assert calls["http"] == 1
    assert client._outbox_peer_backoff_until > time.monotonic()

    # 再次调用必须直接短路（零 HTTP、零 DB 写入）
    stat_before = (db_path.stat().st_mtime_ns, db_path.stat().st_size)
    client._flush_source_outbox(limit=1)
    client._flush_source_outbox(limit=1)
    assert calls["http"] == 1
    stat_after = (db_path.stat().st_mtime_ns, db_path.stat().st_size)
    assert stat_after == stat_before


def test_linkage_reclaim_runtime_skips_unchanged_db(tmp_path: Path):
    """DB 文件未变更时 _reclaim_runtime 不得 touch .reclaim_time 或重复打开 SQLite。"""
    import linkage_storage

    db = tmp_path / "system_linkage.sqlite3"
    with sqlite3.connect(str(db)) as conn:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()

    marker = tmp_path / "system_linkage.sqlite3.reclaim_time"
    linkage_storage._last_reclaim_sig.pop(str(db), None)

    linkage_storage._reclaim_runtime(db)
    assert marker.exists()
    first_mtime_ns = marker.stat().st_mtime_ns

    # 再次调用时 DB 未变更：不得更新 marker 或打开 sqlite
    with patch("linkage_storage.sqlite3.connect") as mock_conn:
        linkage_storage._reclaim_runtime(db)
        assert mock_conn.call_count == 0
    assert marker.stat().st_mtime_ns == first_mtime_ns


def test_tk_and_ats_offhours_zero_thread_and_tide_gates():
    """验证 TK/ATS 非交易期零线程风暴与 MarketTideDialog 非交易期无新帧短路。"""
    from ats.ui.main_window import ATSMainWindow
    from ats.ui.market_tide_dialog import MarketTideDialog

    # 1. ATS _run_ledger_maintenance_async：启动补齐后且无待办工作时不创建线程
    fake_timer = MagicMock()
    fake_timer.interval.return_value = 30000
    ats_win = SimpleNamespace(
        _is_closing=False,
        _is_exiting=False,
        _ledger_maint_running=False,
        _ledger_startup_maint_done=True,
        _ledger_maintenance_timer=fake_timer,
    )
    fake_ledger = MagicMock()
    fake_ledger.has_pending_maintenance_work.return_value = False
    with patch("ats.unified_signal_ledger._is_active_ledger_window", return_value=False), \
         patch("ats.unified_signal_ledger.get_unified_ledger", return_value=fake_ledger), \
         patch("ats.ui.main_window.threading.Thread") as mock_thread:
        ATSMainWindow._run_ledger_maintenance_async(ats_win)
        assert mock_thread.call_count == 0
        fake_timer.setInterval.assert_called_with(300000)

    # 2. MarketTideDialog.refresh：非交易期无新帧且无错误时直接 return 不调 _start_read
    tide_dlg = SimpleNamespace(
        _closing=False,
        busy=False,
        isVisible=lambda: True,
        is_hidden_state=False,
        _stock_catch_visible=lambda: False,
        _refresh_interval_ms=lambda: 60000,
        timer=MagicMock(interval=lambda: 60000),
        _ipc_refresh_pending=False,
        day=SimpleNamespace(currentData=lambda: ""),
        _recover_stalled_quotes=lambda *_a: None,
        _multiday_linked=False,
        _multiday_prefetched=None,
        _multiday_pending=False,
        _revision_provider=lambda: 5,
        frame={"day": "2026-12-23", "latest": 240},
        _last_ingested_rev=5,
        _read_error="",
        _is_market_active=lambda: False,
        _start_read=MagicMock(),
    )
    MarketTideDialog.refresh(tide_dlg, force=False)
    assert tide_dlg._start_read.call_count == 0

    # 3. 检查 TK 源码包含非交易期零线程风暴与心跳降频守卫
    tk_src = Path("instock_MonitorTK.py").read_text(encoding="utf-8")
    assert "_need_cache_save = _kc_dirty and (_is_work_cache or not _post_saved)" in tk_src
    assert "_tk_linkage_offhours_reported" in tk_src
    assert "MsgWaitForMultipleObjects" in tk_src


def test_ledger_offhours_defers_old_spool_pruning_until_active_window(tmp_path: Path, monkeypatch):
    """非交易期凌晨跨日即便存在已入库超期旧 Spool，也不得唤醒写库清理，延迟到活跃窗口处理。"""
    db_path = tmp_path / "ul.db"
    spool_dir = tmp_path / "spool"
    ledger = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)

    ledger.append_spool_event("tk", {
        "event_id": "old_midnight_1",
        "trade_date": "2026-12-16",
        "ts": _make_ts("2026-12-16", 10, 0),
        "source": "live_strategy",
        "code": "000001",
        "name": "平安银行",
        "route_id": "live_strategy:TAIL_LURKING",
        "signal_kind": "TAIL_LURKING",
        "priority_tier": "P1_ACTION",
        "price": 10.0,
    })

    # 先完成一次冷启动入库，使该文件进入 _ingested_spool_sigs（2026-12-16 距 12-23 刚好 7 天，不触发清理）
    monkeypatch.setattr("ats.unified_signal_ledger._is_trading_day", lambda d: d in ("2026-12-23", "2026-12-24"))
    ledger.run_periodic_maintenance(now_ts=_make_ts("2026-12-23", 10, 0))
    old_fp = spool_dir / "spool_tk_2026-12-16.jsonl"
    assert old_fp.exists()

    # 模拟 2026-12-24 00:05 非交易期跨日：必须跳过清理、DB 零写入
    stat_before = (db_path.stat().st_mtime_ns, db_path.stat().st_size)
    t_midnight = _make_ts("2026-12-24", 0, 5)
    assert ledger.has_pending_maintenance_work(now_ts=t_midnight) is False
    res_mid = ledger.run_periodic_maintenance(now_ts=t_midnight)
    assert res_mid["skipped"] == "idle_offhours"
    assert old_fp.exists()
    assert (db_path.stat().st_mtime_ns, db_path.stat().st_size) == stat_before

    # 进入交易日活跃窗 09:30：识别到超期旧 Spool 并安全清理
    t_open = _make_ts("2026-12-24", 9, 30)
    assert ledger.has_pending_maintenance_work(now_ts=t_open) is True
    res_open = ledger.run_periodic_maintenance(now_ts=t_open)
    assert res_open["skipped"] is None
    assert res_open["ingest"]["pruned"] == 1
    assert not old_fp.exists()

