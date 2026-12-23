# -*- coding: utf-8 -*-
"""
tests/test_command_center_and_trap_gate.py — 实盘作战总台、生态诱多门禁、TDX 只读同步与报警回放隔离测试

所有测试严格使用 tmp_path，绝不触碰 D:\JohnsonProgram\instockMonitorTK 生产目录。
"""

from __future__ import annotations

import os
import pickle
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ats.holdings_sync_hub import (
    evaluate_holdings_structure,
    load_manual_holdings,
    parse_tdx_clipboard_text,
    parse_tdx_export_file,
    read_tdx_blk_codes,
    remove_manual_holding,
    sync_all_holdings,
    upsert_manual_holding,
)
from ats.market_regime_and_trap_evaluator import (
    MarketRegimeTrapEvaluator,
    load_minute_cache_daily_ohlc,
)
from ats.today_buyable_selector import build_today_buyable_candidates
from ats.unified_signal_ledger import UnifiedSignalLedger, classify_signal_tier


def _make_ts(day: str, hh: int = 15, mm: int = 0) -> int:
    dt = datetime.strptime(f"{day} {hh:02d}:{mm:02d}:00", "%Y-%m-%d %H:%M:%S")
    return int(dt.timestamp())


def _write_zstd_minute_cache(path: Path, data_map: dict, *, use_zstd: bool = True) -> None:
    payload = {"__version__": 2, "__created_at__": time.time(), "data": data_map}
    blob = pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)
    if use_zstd:
        import zstandard as zstd
        cctx = zstd.ZstdCompressor(level=3)
        with open(path, "wb") as f:
            f.write(cctx.compress(blob))
    else:
        path.write_bytes(blob)


def _bar_arr(bars: list[tuple[str, float, float, float, float]]):
    dt = np.dtype([("time", "i8"), ("open", "f4"), ("high", "f4"), ("low", "f4"), ("close", "f4")])
    arr = np.zeros(len(bars), dtype=dt)
    for i, (day, o, h, l, c) in enumerate(bars):
        arr[i] = (_make_ts(day), o, h, l, c)
    return arr


def _make_market_pulse_db(path: Path, rows: list[tuple]) -> None:
    with sqlite3.connect(str(path)) as conn:
        conn.executescript("""
            CREATE TABLE daily_sentiment (
                date TEXT PRIMARY KEY,
                index_pct REAL,
                breadth_ratio REAL,
                up_count INTEGER,
                down_count INTEGER,
                limit_up INTEGER,
                limit_down INTEGER,
                temperature REAL
            );
            CREATE TABLE current_sentiment_state (
                session_date TEXT PRIMARY KEY,
                state TEXT,
                reason TEXT
            );
        """)
        for d, up, dn, lu, ld, temp, idx_p, st in rows:
            conn.execute(
                "INSERT INTO daily_sentiment VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (d, idx_p, up / max(1, up + dn), up, dn, lu, ld, temp),
            )
            conn.execute("INSERT INTO current_sentiment_state VALUES (?, ?, ?)", (d, st, "test"))
        conn.commit()


def _make_signal_strategy_db(path: Path, rows: list[tuple[str, str, str, str]]) -> None:
    with sqlite3.connect(str(path)) as conn:
        conn.execute("""
            CREATE TABLE signal_message (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_date TEXT,
                code TEXT,
                signal_type TEXT,
                source TEXT
            )
        """)
        conn.executemany(
            "INSERT INTO signal_message (created_date, code, signal_type, source) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()


def test_regime_evaluator_zstd_and_live_repair_override(tmp_path: Path):
    mp_db = tmp_path / "market_pulse.db"
    ss_db = tmp_path / "signal_strategy.db"
    mc_path = tmp_path / "minute_kline_cache.pkl"

    # 盘初 DB 误判为 REPAIR，但实际普跌连跌 + 大涨股次日低开大杀
    _make_market_pulse_db(mp_db, [
        ("2026-12-23", 700, 4800, 40, 50, 12.7, -0.7, "REPAIR"),
        ("2026-12-22", 1200, 4200, 50, 35, 22.0, -0.5, "REPAIR"),
    ])

    # 构造 5 只大涨股票，次日全部低开大杀；另构造 6 只 TAIL_LURKING 全部收红
    data_map = {}
    sig_rows = []
    for i in range(6):
        code = f"60010{i}"
        data_map[code] = _bar_arr([
            ("2026-12-18", 10.0, 10.1, 9.9, 10.0),
            ("2026-12-21", 10.0, 10.8, 10.0, 10.7),   # +7% 大涨
            ("2026-12-22", 10.4, 10.9, 10.1, 10.2),   # 低开诱多后大杀 -4.7%
            ("2026-12-23", 10.0, 10.2, 9.8, 9.9),
        ])
        sig_rows.append(("2026-12-21", code, "gap_up", "live_strategy"))

    for i in range(6):
        code = f"00020{i}"
        data_map[code] = _bar_arr([
            ("2026-12-18", 10.0, 10.1, 9.9, 10.0),
            ("2026-12-21", 10.0, 10.2, 9.95, 10.1),
            ("2026-12-22", 10.15, 10.5, 10.1, 10.4),  # +2.97% 正收益
            ("2026-12-23", 10.4, 10.6, 10.3, 10.5),
        ])
        sig_rows.append(("2026-12-21", code, "TAIL_LURKING", "live_strategy"))

    _write_zstd_minute_cache(mc_path, data_map, use_zstd=True)
    _make_signal_strategy_db(ss_db, sig_rows)

    days, ohlc = load_minute_cache_daily_ohlc(mc_path)
    assert days == ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"]
    assert "600100" in ohlc

    ev = MarketRegimeTrapEvaluator(
        root_dir=tmp_path,
        market_pulse_db=mp_db,
        signal_strategy_db=ss_db,
        minute_cache_path=mc_path,
        lookback_days=10,
    )
    snap = ev.refresh()
    assert snap["regime_light"] == "RED_DEFENSE"
    assert snap["state_overridden"] is True
    assert snap["effective_state"] == "PANIC"
    assert snap["consecutive_down_days"] == 2
    assert snap["suppress_chase_voice"] is True
    assert snap["recent3_big_gain"]["kill3_rate"] == 1.0
    assert "live_strategy:gap_up" in snap["trap_routes"]
    assert "live_strategy:TAIL_LURKING" in snap["allow_routes"]

    # 动态门禁校验
    tier, reason = classify_signal_tier(
        "gap_up", dynamic_trap_routes=set(snap["trap_routes"]), regime_light="RED_DEFENSE"
    )
    assert tier == "P2_WATCH"
    assert reason == "dynamic_trap_gate"


def test_tdx_parsers_merge_and_structure_eval(tmp_path: Path):
    # 1. GBK 固定列宽持仓文件
    hold_txt = (
        "证券代码   证券名称   股票余额   成本价     当前价\n"
        "600519     贵州茅台   100        1500.00    1520.00\n"
        "000002     万科A      200        10.00      9.40\n"
    )
    hold_file = tmp_path / "20261223_持仓.txt"
    hold_file.write_bytes(hold_txt.encode("gb18030"))
    recs = parse_tdx_export_file(hold_file)
    assert len(recs) == 2
    assert recs[0].code == "600519"
    assert recs[0].cost_price == pytest.approx(1500.0)

    # 2. Tab 交割单归集净持仓（买入累加、部分卖出扣减、清仓剔除）
    trade_tsv = (
        "成交日期\t证券代码\t证券名称\t委托类别\t成交价格\t成交数量\n"
        "20261220\t300750\t宁德时代\t证券买入\t200.0\t200\n"
        "20261221\t300750\t宁德时代\t证券卖出\t210.0\t100\n"
        "20261220\t000858\t五粮液\t证券买入\t140.0\t100\n"
        "20261221\t000858\t五粮液\t证券卖出\t142.0\t100\n"
    )
    t_recs = parse_tdx_clipboard_text(trade_tsv)
    assert len(t_recs) == 1
    assert t_recs[0].code == "300750"
    assert t_recs[0].shares == pytest.approx(100.0)

    # 3. .blk 板块解析
    blk = tmp_path / "hold.blk"
    blk.write_text("1600519\n0000002\n1999999\n", encoding="utf-8")
    assert read_tdx_blk_codes(blk) == ["600519", "000002"]

    # 4. 手动持仓 CRUD + 合并优先级
    manual_p = tmp_path / "manual_holdings.json"
    assert upsert_manual_holding("000002", "万科A", 9.8, 100, "2026-12-20", path=manual_p)
    assert upsert_manual_holding("603395", "红四方", 21.5, 100, "2026-12-23", path=manual_p)
    assert len(load_manual_holdings(manual_p)) == 2
    assert remove_manual_holding("603395", path=manual_p)

    merged = sync_all_holdings(
        root_dir=tmp_path,
        manual_holdings_path=manual_p,
        tdx_records=recs,
        include_sbc_watch=False,
    )
    by_code = {r.code: r for r in merged}
    # TDX_EXPORT 优先级高于 MANUAL
    assert by_code["000002"].primary_source == "TDX_EXPORT"
    assert by_code["000002"].cost_price == pytest.approx(10.0)

    # 5. 结构四态判定
    live_df = pd.DataFrame([
        {"code": "600519", "name": "贵州茅台", "trade": 1520.0, "open": 1505.0, "high": 1525.0, "vwap": 1510.0, "llastp": 1500.0, "percent": 1.33},
        {"code": "000002", "name": "万科A", "trade": 9.40, "open": 9.90, "high": 9.95, "vwap": 9.60, "llastp": 10.00, "percent": -6.0},
    ]).set_index("code", drop=False)
    evals = evaluate_holdings_structure(merged, live_df=live_df, today_str="2026-12-23", hhmm_int=1030)
    ev_map = {e["code"]: e for e in evals}
    assert ev_map["000002"]["status_code"] == "STOP_LOSS"
    assert ev_map["600519"]["status_code"] == "HOLD"


def test_ledger_alert_spool_and_zstd_settlement(tmp_path: Path):
    db_path = tmp_path / "unified_ledger.db"
    spool_dir = tmp_path / "spool"
    mc_path = tmp_path / "minute_kline_cache.pkl"

    ledger = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)
    assert ledger.append_spool_event("tk", {
        "event_id": "ev1",
        "trade_date": "2026-12-22",
        "ts": _make_ts("2026-12-22", 14, 30),
        "source": "live_strategy",
        "code": "000100",
        "name": "TCL科技",
        "route_id": "live_strategy:TAIL_LURKING",
        "signal_kind": "TAIL_LURKING",
        "priority_tier": "P1_ACTION",
        "price": 10.0,
    })
    assert ledger.append_alert_spool("ats", {
        "trade_date": "2026-12-23",
        "ts": _make_ts("2026-12-23", 10, 5),
        "source": "潮汐捕手",
        "code": "000100",
        "name": "TCL科技",
        "priority_tier": "P1_ACTION",
        "trigger_price": 10.2,
        "buyable_status": "可买",
        "delivery_status": "DELIVERED",
        "reason": "承接低吸放行",
        "voice_text": "潮汐捕手 TCL科技 承接低吸",
    })

    ing = ledger.ingest_spools(max_files=10)
    assert ing["inserted"] == 1
    assert ing["alerts_inserted"] == 1

    alerts = ledger.query_alert_broadcasts(only_delivered=True, only_buyable=True)
    assert len(alerts) == 1
    assert alerts[0]["code"] == "000100"

    _write_zstd_minute_cache(mc_path, {
        "000100": _bar_arr([
            ("2026-12-22", 9.9, 10.1, 9.8, 10.0),
            ("2026-12-23", 10.1, 10.5, 10.0, 10.3),
        ])
    }, use_zstd=True)
    st = ledger.settle_outcomes_from_minute_cache(mc_path, min_samples=1)
    assert st["settled"] == 1
    assert st["scorecard_count"] == 1


def test_buyable_selector_red_defense_gate(tmp_path: Path):
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")
    ledger.append_spool_event("tk", {
        "event_id": "e_tail",
        "trade_date": "2026-12-23",
        "ts": time.time(),
        "source": "live_strategy",
        "code": "000333",
        "name": "美的集团",
        "route_id": "live_strategy:TAIL_LURKING",
        "signal_kind": "TAIL_LURKING",
        "priority_tier": "P1_ACTION",
        "price": 70.0,
    })
    ledger.append_spool_event("tk", {
        "event_id": "e_chase",
        "trade_date": "2026-12-23",
        "ts": time.time(),
        "source": "live_strategy",
        "code": "000999",
        "name": "追高股",
        "route_id": "live_strategy:BREAKOUT_STAR",
        "signal_kind": "BREAKOUT_STAR",
        "priority_tier": "P1_ACTION",
        "price": 20.0,
    })
    ledger.ingest_spools()

    live_df = pd.DataFrame([
        {"code": "000333", "name": "美的集团", "trade": 70.5, "percent": 1.2, "vwap": 70.2},
        {"code": "000999", "name": "追高股", "trade": 21.6, "percent": 7.8, "vwap": 20.5},
    ]).set_index("code", drop=False)

    regime = {
        "trade_date": "2026-12-23",
        "regime_light": "RED_DEFENSE",
        "trap_routes": ["live_strategy:BREAKOUT_STAR"],
        "trap_signal_types": ["BREAKOUT_STAR"],
    }
    res = build_today_buyable_candidates(
        live_df=live_df,
        regime_snapshot=regime,
        ledger=ledger,
        root_dir=tmp_path,
        only_allowed=True,
        only_buyable=True,
    )
    codes = [r["code"] for r in res["rows"]]
    assert "000333" in codes
    assert "000999" not in codes
    assert res["blocked_count"] >= 1


def test_command_center_dialog_qt_smoke(tmp_path: Path):
    from PyQt6.QtWidgets import QApplication
    from ats.ui.command_center_dialog import CommandCenterDialog

    app = QApplication.instance() or QApplication([])
    assert app is not None

    mp_db = tmp_path / "market_pulse.db"
    _make_market_pulse_db(mp_db, [("2026-12-23", 700, 4800, 40, 50, 12.7, -0.7, "PANIC")])
    ev = MarketRegimeTrapEvaluator(root_dir=tmp_path, market_pulse_db=mp_db)
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")
    manual_p = tmp_path / "manual_holdings.json"
    upsert_manual_holding("600519", "贵州茅台", 1500.0, 100, "2026-12-22", path=manual_p)

    live_df = pd.DataFrame([
        {"code": "600519", "name": "贵州茅台", "trade": 1520.0, "open": 1505.0, "high": 1525.0, "vwap": 1510.0, "llastp": 1500.0, "percent": 1.33},
    ]).set_index("code", drop=False)

    dlg = CommandCenterDialog(
        live_df_provider=lambda: live_df,
        root_dir=tmp_path,
        manual_holdings_path=manual_p,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg.refresh_async(force_regime=True)
    deadline = time.time() + 5.0
    while dlg.tbl_holdings.rowCount() == 0 and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)

    assert dlg.tbl_holdings.rowCount() == 1
    assert "RED_DEFENSE" in dlg._last_payload["regime"]["regime_light"]
    dlg.close()
    app.processEvents()


def test_alert_notifier_ring_history_and_t1_guard():
    from ats.alert_notifier import AlertNotifier
    notifier = AlertNotifier.get_instance()
    notifier._record_alert_event(
        {"code": "600519", "name": "贵州茅台", "reason": "测试回放留痕", "score": 90.0, "source": "潮汐捕手", "price": 1520.0},
        "COOLDOWN",
    )
    hist = notifier.get_recent_alerts(limit=5)
    assert any(h.get("reason") == "测试回放留痕" and h.get("delivery_status") == "COOLDOWN" for h in hist)

    # 静态核验 stock_live_strategy.py 中已存在 T+1 拦截与 P2_WATCH ALERT/MOMENTUM 降噪
    src = Path("stock_live_strategy.py").read_text(encoding="utf-8")
    assert "_is_t1_blocked_sell" in src
    assert 'sig_type in ("ALERT", "MOMENTUM") and not is_priority and not _is_holding' in src


def test_ingest_spools_throttled_never_prunes_uningested_files(tmp_path: Path):
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "spool")
    old_days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"]
    for i, d in enumerate(old_days):
        ledger.append_spool_event("tk", {
            "event_id": f"old_{i}",
            "trade_date": d,
            "ts": _make_ts(d, 10, 0),
            "source": "live_strategy",
            "code": f"60000{i}",
            "name": f"测试{i}",
            "route_id": "live_strategy:TAIL_LURKING",
            "signal_kind": "TAIL_LURKING",
            "priority_tier": "P1_ACTION",
            "price": 10.0,
        })

    now_ts = float(_make_ts("2026-12-23", 10, 0))
    # 第一批仅允许导入 2 个，绝不能误删剩余 3 个未导入旧 Spool
    r1 = ledger.ingest_spools_throttled(min_interval_sec=0.0, max_files=2, prune_older_days=7, now_ts=now_ts)
    assert r1["inserted"] == 2
    assert r1["pruned"] == 2
    remaining = sorted(p.name for p in (tmp_path / "spool").glob("spool_*.jsonl"))
    assert len(remaining) == 3

    # 第二批放宽到 200 后，剩余 3 个全部入库并安全清理
    r2 = ledger.ingest_spools_throttled(min_interval_sec=0.0, max_files=200, prune_older_days=7, now_ts=now_ts + 30.0)
    assert r2["inserted"] == 3
    assert r2["pruned"] == 3
    assert list((tmp_path / "spool").glob("spool_*.jsonl")) == []


def test_periodic_maintenance_morning_startup_catchup_and_lease(tmp_path: Path):
    db_path = tmp_path / "ul.db"
    spool_dir = tmp_path / "spool"
    mc_path = tmp_path / "minute_kline_cache.pkl"

    ledger1 = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)
    ledger1.append_spool_event("tk", {
        "event_id": "hist_1",
        "trade_date": "2026-12-22",
        "ts": _make_ts("2026-12-22", 14, 30),
        "source": "live_strategy",
        "code": "000100",
        "name": "TCL科技",
        "route_id": "live_strategy:TAIL_LURKING",
        "signal_kind": "TAIL_LURKING",
        "priority_tier": "P1_ACTION",
        "price": 10.0,
    })
    _write_zstd_minute_cache(mc_path, {
        "000100": _bar_arr([
            ("2026-12-22", 9.9, 10.1, 9.8, 10.0),
            ("2026-12-23", 10.1, 10.6, 10.0, 10.4),
        ])
    }, use_zstd=True)

    # 模拟早盘 09:35 冷启动：不等 15:06，立即自动消化积压并补结算历史 PENDING
    ts_morning = float(_make_ts("2026-12-23", 9, 35))
    res1 = ledger1.run_periodic_maintenance(minute_cache_path=mc_path, now_ts=ts_morning)
    assert res1["skipped"] is None
    assert res1["ingest"]["inserted"] == 1
    assert res1["settled"] is not None
    assert res1["settled"]["settled"] == 1

    # 同 25s 窗口内第二个进程/实例应命中跨进程租约跳过
    ledger2 = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)
    res_lease = ledger2.run_periodic_maintenance(minute_cache_path=mc_path, now_ts=ts_morning + 5.0)
    assert res_lease["skipped"] == "lease_held"

    # 26s 后租约到期，可正常再次执行
    res_after = ledger2.run_periodic_maintenance(minute_cache_path=mc_path, now_ts=ts_morning + 26.0)
    assert res_after["skipped"] is None


def test_tk_and_ats_auto_ledger_daemon_markers():
    tk_src = Path("instock_MonitorTK.py").read_text(encoding="utf-8")
    ats_src = Path("ats/ui/main_window.py").read_text(encoding="utf-8")
    assert "start_ledger_maintenance_daemon(" in tk_src
    assert "QTimer.singleShot(3000, self._run_ledger_maintenance_async)" in ats_src
