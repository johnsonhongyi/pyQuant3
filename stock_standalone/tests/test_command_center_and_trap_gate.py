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


_MODULE_QAPP = None


def _get_qapp():
    global _MODULE_QAPP
    from PyQt6.QtWidgets import QApplication
    _MODULE_QAPP = QApplication.instance() or _MODULE_QAPP or QApplication([])
    return _MODULE_QAPP


def test_command_center_dialog_qt_smoke(tmp_path: Path):
    from ats.ui.command_center_dialog import CommandCenterDialog
    from ats.ui.styles import flush_config_writer

    app = _get_qapp()
    assert app is not None

    mp_db = tmp_path / "market_pulse.db"
    empty_min_pkl = tmp_path / "empty_minute.pkl"
    _make_market_pulse_db(mp_db, [("2026-12-23", 700, 4800, 40, 50, 12.7, -0.7, "PANIC")])
    ev = MarketRegimeTrapEvaluator(root_dir=tmp_path, market_pulse_db=mp_db, minute_cache_path=empty_min_pkl)
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")
    manual_p = tmp_path / "manual_holdings.json"
    upsert_manual_holding("600519", "贵州茅台", 1500.0, 100, "2026-12-22", path=manual_p)

    live_df = pd.DataFrame([
        {"code": "600519", "name": "贵州茅台", "trade": 1520.0, "open": 1505.0, "high": 1525.0, "vwap": 1510.0, "llastp": 1500.0, "percent": 1.33},
    ]).set_index("code", drop=False)

    dlg = CommandCenterDialog(
        live_df_provider=lambda: live_df,
        root_dir=tmp_path,
        minute_cache_path=empty_min_pkl,
        manual_holdings_path=manual_p,
        layout_config_path=tmp_path / "cc_smoke_layout.json",
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg.show()
    app.processEvents()
    dlg.refresh_async(force_regime=True)
    deadline = time.time() + 5.0
    while dlg.tbl_holdings.rowCount() == 0 and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)

    assert dlg.tbl_holdings.rowCount() == 1
    assert "RED_DEFENSE" in dlg._last_payload["regime"]["regime_light"]
    dlg.close()
    flush_config_writer(timeout_sec=2.0)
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


def _make_sample_cc_payload():
    return {
        "regime": {
            "regime_light": "RED_DEFENSE",
            "regime_label": "🔴 主杀/诱多防御期",
            "up_count": 2683,
            "down_count": 2672,
            "temperature": 50.1,
            "consecutive_down_days": 0,
            "recent3_big_gain": {"gap_down_rate": 0.453, "kill3_rate": 0.329, "avg_t1_close": -0.93},
            "action_guidance": "冻结追涨突破",
            "route_stats": [
                {
                    "route_id": "hot_pool:FIRST_OBSERVER",
                    "label_cn": "热榜初现趋势",
                    "sample_count": 2744,
                    "gap_down_rate": 0.283,
                    "kill3_rate": 0.141,
                    "bull_trap_rate": 0.075,
                    "win_rate": 0.432,
                    "avg_t1_open": -0.05,
                    "avg_t1_high": 2.18,
                    "avg_t1_close": -0.18,
                    "avg_t3_close": -0.53,
                    "auto_gate": "DOWNWEIGHT",
                }
            ],
        },
        "holdings": [
            {
                "source_label": "交易记录",
                "code": "300014",
                "name": "亿纬锂能",
                "buy_date": "2026-12-21",
                "cost_price": 40.67,
                "current_price": 40.39,
                "pnl_pct": -0.69,
                "max_pnl_pct": 2.1,
                "giveback_pct": 2.8,
                "status_code": "HOLD",
                "status_label": "🟢 结构完好·持有",
                "action_hint": "低于VWAP留意支撑",
                "invalid_price": 39.20,
            },
            {
                "source_label": "交易记录",
                "code": "300033",
                "name": "同花顺",
                "buy_date": "2026-12-18",
                "cost_price": 194.23,
                "current_price": 194.23,
                "pnl_pct": -0.28,
                "max_pnl_pct": 2.3,
                "giveback_pct": 2.6,
                "status_code": "HOLD",
                "status_label": "🟢 结构完好·持有",
                "action_hint": "站稳结构",
                "invalid_price": 193.00,
            },
        ],
        "buyable": {
            "allowed_count": 2,
            "blocked_count": 100,
            "rows": [
                {
                    "code": "000795",
                    "name": "英洛华",
                    "buy_style": "承接低吸",
                    "buyable_status": "可买",
                    "room_to_limit_pct": 5.3,
                    "trigger_price": 10.56,
                    "current_price": 10.56,
                    "day_pct": 4.66,
                    "vwap_bias_pct": 3.83,
                    "post_trigger_pct": 0.0,
                    "invalid_price": 10.12,
                    "gate_status": "WARN",
                    "gate_reason": "轻仓试错",
                    "reason": "承接良好",
                },
                {
                    "code": "688556",
                    "name": "高测股份",
                    "buy_style": "主线起爆",
                    "buyable_status": "可买",
                    "room_to_limit_pct": 11.3,
                    "trigger_price": 8.50,
                    "current_price": 8.50,
                    "day_pct": 8.70,
                    "vwap_bias_pct": 0.83,
                    "post_trigger_pct": 0.0,
                    "invalid_price": 8.39,
                    "gate_status": "WARN",
                    "gate_reason": "轻仓试错",
                    "reason": "放量起爆",
                },
            ],
        },
        "alerts": [
            {
                "time_str": "10:05:12",
                "source": "潮汐捕手",
                "code": "000795",
                "name": "英洛华",
                "priority_tier": "P1_ACTION",
                "trigger_price": 10.56,
                "live_price": 10.60,
                "post_pct": 0.38,
                "delivery_status": "DELIVERED",
                "voice_text": "潮汐捕手 英洛华 承接低吸",
            },
            {
                "time_str": "10:06:01",
                "source": "潮汐捕手",
                "code": "688556",
                "name": "高测股份",
                "priority_tier": "P1_ACTION",
                "trigger_price": 8.50,
                "live_price": 8.52,
                "post_pct": 0.24,
                "delivery_status": "DELIVERED",
                "voice_text": "潮汐捕手 高测股份 主线起爆",
            },
        ],
    }


def test_command_center_click_keynav_sbc_and_context_menu_detail(tmp_path: Path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from ats.ui.command_center_dialog import CommandCenterDialog

    app = _get_qapp()
    layout_p = tmp_path / "cc_layout.json"
    ev = MarketRegimeTrapEvaluator(root_dir=tmp_path, market_pulse_db=tmp_path / "mp.db")
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")

    dlg = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=layout_p,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    linked: list[tuple[str, str]] = []
    sbcs: list[tuple[str, str]] = []
    details: list[tuple[str, str]] = []
    dlg.code_selected.connect(lambda c, n: linked.append((c, n)))
    dlg.open_sbc_requested.connect(lambda c, n: sbcs.append((c, n)))
    dlg.open_detail_requested.connect(lambda c, n: details.append((c, n)))

    dlg.show()
    app.processEvents()
    payload = _make_sample_cc_payload()
    dlg._apply_payload(payload)
    app.processEvents()

    # 1. 单击持仓表、可买表、报警表均触发联动而非打开详情
    dlg.tbl_holdings.cellClicked.emit(0, 1)
    dlg.tbl_buyable.cellClicked.emit(0, 0)
    dlg.tbl_alerts.cellClicked.emit(0, 2)
    assert linked == [("300014", "亿纬锂能"), ("000795", "英洛华"), ("000795", "英洛华")]
    assert details == []

    # 2. 键盘上下键切行触发上下联动，且不重复双发
    linked.clear()
    dlg.tbl_holdings.setCurrentCell(0, 1)
    app.processEvents()
    linked.clear()
    QTest.keyClick(dlg.tbl_holdings, Qt.Key.Key_Down)
    app.processEvents()
    assert linked == [("300033", "同花顺")]

    linked.clear()
    QTest.keyClick(dlg.tbl_holdings, Qt.Key.Key_Up)
    app.processEvents()
    assert linked == [("300014", "亿纬锂能")]

    # 3. 双击保持打开 SBC 不变
    dlg.tbl_holdings.cellDoubleClicked.emit(1, 1)
    assert sbcs == [("300033", "同花顺")]

    # 4. 右键菜单包含「查看...个股详情」并发射 open_detail_requested
    for builder, expected in (
        (lambda: dlg._build_holdings_context_menu(1), ("300033", "同花顺")),
        (lambda: dlg._build_buyable_context_menu(0), ("000795", "英洛华")),
        (lambda: dlg._build_alerts_context_menu(1), ("688556", "高测股份")),
    ):
        details.clear()
        menu = builder()
        assert menu is not None
        detail_acts = [a for a in menu.actions() if "个股详情" in a.text()]
        assert len(detail_acts) == 1
        detail_acts[0].trigger()
        assert details == [expected]

    # 5. 二次刷新保持选中行且不误发 code_selected
    dlg.tbl_holdings.selectRow(1)
    dlg.tbl_holdings.setCurrentCell(1, 1)
    app.processEvents()
    linked.clear()
    dlg._apply_payload(payload)
    app.processEvents()
    assert dlg.tbl_holdings.currentRow() == 1
    assert linked == []

    # 6. 静态核验 main_window.py 信号接线
    mw_src = Path("ats/ui/main_window.py").read_text(encoding="utf-8")
    assert "dlg.code_selected.connect(self.link_stock)" in mw_src
    assert "dlg.open_sbc_requested.connect(self.open_sbc_for_stock)" in mw_src
    assert "dlg.open_detail_requested.connect(self.on_stock_clicked)" in mw_src

    dlg.close()
    app.processEvents()


def test_command_center_compact_columns_and_header_persistence(tmp_path: Path):
    import json
    from ats.ui.command_center_dialog import CommandCenterDialog
    from ats.ui.styles import flush_config_writer

    app = _get_qapp()
    ev = MarketRegimeTrapEvaluator(root_dir=tmp_path, market_pulse_db=tmp_path / "mp.db")
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")

    # 1. 旧版 100px 占位配置应自动升级为极窄默认列，并在有数据后完成一次自动适配
    layout_placeholder = tmp_path / "cc_placeholder.json"
    layout_placeholder.write_text(json.dumps({
        "geometry": [10, 10, 1380, 820],
        "hold_widths": [100] * 10,
        "buy_widths": [100] * 12,
        "route_widths": [100] * 11 + [242],
        "alert_widths": [100] * 9 + [432],
    }), encoding="utf-8")

    dlg1 = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=layout_placeholder,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg1.show()
    app.processEvents()
    dlg1._apply_payload(_make_sample_cc_payload())
    app.processEvents()

    cost_w = dlg1.tbl_holdings.columnWidth(4)
    vwap_w = dlg1.tbl_buyable.columnWidth(7)
    code_w = dlg1.tbl_buyable.columnWidth(0)
    assert 50 <= cost_w <= 80
    assert 60 <= vwap_w <= 88
    assert code_w < 100

    # 2. 用户手动调整列宽并关闭，重开后应精准恢复且不被自动适配覆盖
    dlg1.tbl_holdings.setColumnWidth(4, 117)
    dlg1.tbl_buyable.setColumnWidth(7, 123)
    app.processEvents()
    dlg1.close()
    flush_config_writer(timeout_sec=2.0)
    app.processEvents()

    dlg2 = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=layout_placeholder,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg2.show()
    app.processEvents()
    dlg2._apply_payload(_make_sample_cc_payload())
    app.processEvents()

    assert dlg2.tbl_holdings.columnWidth(4) == 117
    assert dlg2.tbl_buyable.columnWidth(7) == 123
    dlg2.close()
    flush_config_writer(timeout_sec=2.0)
    app.processEvents()

    # 3. 旧版用户已手动调整过的非占位宽度应在迁移时无损保留
    layout_custom = tmp_path / "cc_custom_legacy.json"
    custom_hold = [72, 64, 80, 88, 91, 70, 68, 110, 120, 205]
    layout_custom.write_text(json.dumps({
        "geometry": [10, 10, 1380, 820],
        "hold_widths": custom_hold,
    }), encoding="utf-8")
    dlg3 = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=layout_custom,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg3.show()
    app.processEvents()
    assert dlg3.tbl_holdings.columnWidth(4) == 91
    assert dlg3.tbl_holdings.columnWidth(0) == 72
    dlg3.close()
    flush_config_writer(timeout_sec=2.0)
    app.processEvents()


def test_command_center_independent_window_magnetic_dock_and_stats(tmp_path: Path):
    from PyQt6.QtCore import QRect, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QWidget
    from ats.ui.command_center_dialog import CommandCenterDialog, _format_dock_window_title
    from ats.ui.styles import flush_config_writer, load_config_node
    from tk_gui_modules.magnetic_dock import QtMagneticDockAdapter, _handle_caption

    app = _get_qapp()
    owner_stub = QWidget()
    owner_stub.show()
    layout_p = tmp_path / "cc_dock_layout.json"
    ev = MarketRegimeTrapEvaluator(root_dir=tmp_path, market_pulse_db=tmp_path / "mp.db")
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")

    dlg = CommandCenterDialog(
        parent=owner_stub,
        root_dir=tmp_path,
        layout_config_path=layout_p,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )

    # 1. 系统级独立顶层窗口：parent() 为 None、保留 _py_parent、默认不置顶、WA_QuitOnClose=False
    assert dlg.parent() is None
    assert dlg._py_parent is owner_stub
    flags = dlg.windowFlags()
    assert bool(flags & Qt.WindowType.Window)
    assert not bool(flags & Qt.WindowType.WindowStaysOnTopHint)
    assert dlg.testAttribute(Qt.WidgetAttribute.WA_QuitOnClose) is False
    assert isinstance(dlg._magnetic_dock, QtMagneticDockAdapter)

    dlg.show()
    app.processEvents()

    # 2. 磁吸标题统计纯函数与 _handle_caption 协议验证
    payload = _make_sample_cc_payload()
    payload["holdings"][0]["status_code"] = "TAKE_PROFIT"
    title_str = _format_dock_window_title(payload)
    assert title_str == "🎯 实盘决策与持仓作战总台 | 🔴防 盈1 买2 (共 2 只)"
    cap_title, cap_stats = _handle_caption("作战总台", title_str)
    assert cap_title == "🔴防 盈1 买2"
    assert cap_stats == "2只"

    # 3. 模拟贴边隐藏为磁吸把手，验证隐藏态低频保鲜、实时更新把手统计、跳过隐藏表重绘
    dlg.anchor_edge = "right"
    dlg.normal_geometry = QRect(dlg.geometry())
    dlg.hide_to_edge()
    app.processEvents()

    assert dlg.is_hidden_state is True
    assert dlg._timer.isActive() is True
    assert dlg._timer.interval() >= 15000
    assert dlg._magnetic_dock.handle is not None

    prev_rows = dlg.tbl_holdings.rowCount()
    dlg._apply_payload(payload)
    app.processEvents()
    assert dlg.windowTitle() == title_str
    assert dlg._needs_full_render is True
    assert dlg.tbl_holdings.rowCount() == prev_rows  # 隐藏态跳过全表重绘
    assert dlg._magnetic_dock.handle._title == "🔴防 盈1 买2"
    assert dlg._magnetic_dock.handle._stats == "2只"
    assert "🔴防 盈1 买2" in dlg._magnetic_dock.handle.toolTip()

    # 4. 从磁吸把手展开后立即补齐表格渲染并切回 10s 常规间隔
    dlg.show_normal_position()
    app.processEvents()
    assert dlg.is_hidden_state is False
    assert dlg._needs_full_render is False
    assert dlg.tbl_holdings.rowCount() == 2
    assert dlg._timer.interval() == 10000

    # 5. 贴边展开态按 Esc 收回把手；展开后 T 键切换置顶自动退出磁吸并持久化，取消置顶恢复原贴边
    dlg.anchor_edge = "right"
    dlg.normal_geometry = QRect(dlg.geometry())
    QTest.keyClick(dlg, Qt.Key.Key_Escape)
    app.processEvents()
    assert dlg.is_hidden_state is True

    dlg.show_normal_position()
    app.processEvents()
    dlg._toggle_stay_on_top()
    app.processEvents()
    assert dlg.stays_on_top is True
    assert dlg.anchor_edge is None
    assert dlg.chk_on_top.isChecked() is True
    flush_config_writer(timeout_sec=2.0)
    assert load_config_node("stays_on_top", False, config_path=str(layout_p)) is True

    dlg._toggle_stay_on_top()
    app.processEvents()
    assert dlg.stays_on_top is False
    assert dlg.anchor_edge == "right"

    # 6. 关闭时销毁把手并停表
    dlg.close()
    app.processEvents()
    assert dlg._timer.isActive() is False
    assert dlg._magnetic_dock._closed is True

    owner_stub.close()
    app.processEvents()

    # 7. 静态核验 ATSWindowManager 与 main_window.py 接线
    wm_src = Path("ats/ui/ats_window_manager.py").read_text(encoding="utf-8")
    assert 'windows["command_center_dialog"] = cc_dlg' in wm_src
    assert 'win_name == "command_center_dialog"' in wm_src
    mw_src = Path("ats/ui/main_window.py").read_text(encoding="utf-8")
    assert "def open_command_center(self, cold_start: bool = False):" in mw_src
    assert "cc_dlg.close()" in mw_src


def test_command_center_full_column_sorting_and_persistence(tmp_path: Path):
    from PyQt6.QtCore import Qt
    from ats.ui.command_center_dialog import CommandCenterDialog
    from ats.ui.styles import flush_config_writer, load_config_node

    app = _get_qapp()
    layout_p = tmp_path / "cc_sort_layout.json"
    ev = MarketRegimeTrapEvaluator(root_dir=tmp_path, market_pulse_db=tmp_path / "mp.db")
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")

    payload = {
        "regime": {
            "regime_light": "RED_DEFENSE",
            "regime_label": "🔴 主杀/诱多防御期",
            "recent3_big_gain": {"gap_down_rate": 0.45, "kill3_rate": 0.32, "avg_t1_close": -0.9},
            "action_guidance": "控制仓位",
            "route_stats": [
                {
                    "route_id": "r_a",
                    "label_cn": "路由A",
                    "sample_count": 771,
                    "gap_down_rate": 0.30,
                    "kill3_rate": 0.16,
                    "bull_trap_rate": 0.08,
                    "win_rate": 0.41,
                    "avg_t1_open": -0.06,
                    "avg_t1_high": 2.14,
                    "avg_t1_close": -0.30,
                    "avg_t3_close": None,
                    "auto_gate": "DOWNWEIGHT",
                },
                {
                    "route_id": "r_b",
                    "label_cn": "路由B",
                    "sample_count": 3013,
                    "gap_down_rate": 0.49,
                    "kill3_rate": 0.32,
                    "bull_trap_rate": 0.09,
                    "win_rate": 0.32,
                    "avg_t1_open": -0.63,
                    "avg_t1_high": 1.69,
                    "avg_t1_close": -1.29,
                    "avg_t3_close": -3.95,
                    "auto_gate": "BLOCK_TRAP",
                },
                {
                    "route_id": "r_c",
                    "label_cn": "路由C",
                    "sample_count": 427,
                    "gap_down_rate": 0.21,
                    "kill3_rate": 0.10,
                    "bull_trap_rate": 0.05,
                    "win_rate": 0.58,
                    "avg_t1_open": 0.50,
                    "avg_t1_high": 3.20,
                    "avg_t1_close": 1.10,
                    "avg_t3_close": 2.40,
                    "auto_gate": "ALLOW",
                },
            ],
        },
        "holdings": [
            {
                "source_label": "交易记录",
                "code": "300014",
                "name": "亿纬锂能",
                "buy_date": "2026-12-21",
                "cost_price": 40.67,
                "current_price": 40.88,
                "pnl_pct": 0.52,
                "max_pnl_pct": 2.1,
                "giveback_pct": 1.6,
                "status_code": "HOLD",
                "status_label": "🟢 结构完好·持有",
                "action_hint": "站稳结构",
                "invalid_price": 40.43,
            },
            {
                "source_label": "模拟账户",
                "code": "688371",
                "name": "菲沃泰",
                "buy_date": "",
                "cost_price": 16.41,
                "current_price": 22.75,
                "pnl_pct": 38.67,
                "max_pnl_pct": 39.9,
                "giveback_pct": 1.2,
                "status_code": "TAKE_PROFIT",
                "status_label": "🟡 锁盈预警",
                "action_hint": "高位分歧",
                "invalid_price": 21.57,
            },
            {
                "source_label": "交易记录",
                "code": "001965",
                "name": "招商公路",
                "buy_date": "2026-12-23",
                "cost_price": 10.74,
                "current_price": 10.10,
                "pnl_pct": -5.96,
                "max_pnl_pct": 8.6,
                "giveback_pct": 2.9,
                "status_code": "STOP_LOSS",
                "status_label": "🔴 破位止损",
                "action_hint": "风控减仓",
                "invalid_price": 10.50,
            },
        ],
        "buyable": {
            "allowed_count": 2,
            "blocked_count": 1,
            "rows": [
                {
                    "code": "601288",
                    "name": "农业银行",
                    "buy_style": "承接低吸",
                    "buyable_status": "可买",
                    "room_to_limit_pct": 7.5,
                    "trigger_price": 7.72,
                    "current_price": 7.72,
                    "day_pct": 2.52,
                    "vwap_bias_pct": 1.05,
                    "post_trigger_pct": 0.0,
                    "invalid_price": 7.60,
                    "gate_status": "ALLOW",
                    "gate_reason": "放行",
                    "reason": "承接稳",
                },
                {
                    "code": "688225",
                    "name": "亚信集团",
                    "buy_style": "承接低吸",
                    "buyable_status": "可买",
                    "room_to_limit_pct": 10.4,
                    "trigger_price": 18.58,
                    "current_price": 18.58,
                    "day_pct": 9.62,
                    "vwap_bias_pct": 1.14,
                    "post_trigger_pct": -0.5,
                    "invalid_price": 18.28,
                    "gate_status": "WARN",
                    "gate_reason": "轻仓",
                    "reason": "弹性大",
                },
                {
                    "code": "603257",
                    "name": "中国瑞林",
                    "buy_style": "主线起爆",
                    "buyable_status": "不可买",
                    "room_to_limit_pct": 5.1,
                    "trigger_price": 46.06,
                    "current_price": 46.06,
                    "day_pct": 4.87,
                    "vwap_bias_pct": 1.52,
                    "post_trigger_pct": 1.2,
                    "invalid_price": 45.14,
                    "gate_status": "BLOCK",
                    "gate_reason": "封禁",
                    "reason": "诱多",
                },
            ],
        },
        "alerts": [
            {
                "trade_date": "2026-12-24",
                "ts": 1766541900.0,
                "time_str": "10:05:00",
                "source": "潮汐捕手",
                "code": "000795",
                "name": "英洛华",
                "priority_tier": "P1_ACTION",
                "trigger_price": 10.56,
                "live_price": 10.60,
                "post_pct": 0.38,
                "delivery_status": "DELIVERED",
                "voice_text": "昨日早盘",
            },
            {
                "trade_date": "2026-12-25",
                "ts": 1766624400.0,
                "time_str": "09:00:00",
                "source": "龙头突击",
                "code": "688556",
                "name": "高测股份",
                "priority_tier": "P0_PROTECT",
                "trigger_price": 8.50,
                "live_price": 8.20,
                "post_pct": -3.53,
                "delivery_status": "SILENT",
                "voice_text": "今日竞价",
            },
            {
                "trade_date": "2026-12-25",
                "ts": 1766628300.0,
                "time_str": "10:05:00",
                "source": "天梯",
                "code": "300014",
                "name": "亿纬锂能",
                "priority_tier": "P2_WATCH",
                "trigger_price": 40.00,
                "live_price": 40.88,
                "post_pct": 2.20,
                "delivery_status": "COOLDOWN",
                "voice_text": "今日盘中",
            },
        ],
    }

    def _col_texts(tbl, col):
        return [tbl.item(r, col).text() for r in range(tbl.rowCount())]

    dlg = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=layout_p,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg.show()
    app.processEvents()
    dlg._apply_payload(payload)
    app.processEvents()

    # 1. 四张表全部启用排序且默认保留原始顺序
    for tbl in (dlg.tbl_holdings, dlg.tbl_buyable, dlg.tbl_routes, dlg.tbl_alerts):
        assert tbl.isSortingEnabled() is True
        assert tbl.horizontalHeader().sectionsClickable() is True
        assert tbl.horizontalHeader().sortIndicatorSection() == -1
    assert _col_texts(dlg.tbl_holdings, 1) == ["300014", "688371", "001965"]

    # 2. 持仓表：浮盈%、最高/回吐、结构状态、买日(空值双方向沉底)
    dlg.tbl_holdings.sortByColumn(6, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_holdings, 1) == ["688371", "300014", "001965"]
    dlg.tbl_holdings.sortByColumn(7, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_holdings, 1) == ["688371", "001965", "300014"]
    dlg.tbl_holdings.sortByColumn(8, Qt.SortOrder.AscendingOrder)
    assert _col_texts(dlg.tbl_holdings, 1) == ["001965", "688371", "300014"]
    dlg.tbl_holdings.sortByColumn(3, Qt.SortOrder.AscendingOrder)
    assert _col_texts(dlg.tbl_holdings, 3) == ["2026-12-21", "2026-12-23", "-"]
    dlg.tbl_holdings.sortByColumn(3, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_holdings, 3) == ["2026-12-23", "2026-12-21", "-"]
    # 验证排序后 UserRole 浮点值仍可被右键菜单读取
    dlg.tbl_holdings.sortByColumn(4, Qt.SortOrder.AscendingOrder)
    assert float(dlg.tbl_holdings.item(0, 4).data(Qt.ItemDataRole.UserRole)) == 10.74

    # 3. 可买表：可买度(状态+数值空间)、门禁等级、涨幅%
    dlg.tbl_buyable.sortByColumn(3, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_buyable, 0) == ["688225", "601288", "603257"]
    dlg.tbl_buyable.sortByColumn(10, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_buyable, 0) == ["601288", "688225", "603257"]
    dlg.tbl_buyable.sortByColumn(6, Qt.SortOrder.AscendingOrder)
    assert _col_texts(dlg.tbl_buyable, 0) == ["601288", "603257", "688225"]

    # 4. 路由归集表：样本数、T3收均(空值双方向沉底)、门禁等级
    dlg.tbl_routes.sortByColumn(2, Qt.SortOrder.AscendingOrder)
    assert _col_texts(dlg.tbl_routes, 0) == ["r_c", "r_a", "r_b"]
    dlg.tbl_routes.sortByColumn(10, Qt.SortOrder.AscendingOrder)
    assert _col_texts(dlg.tbl_routes, 10) == ["-3.95%", "+2.40%", "-"]
    dlg.tbl_routes.sortByColumn(10, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_routes, 10) == ["+2.40%", "-3.95%", "-"]
    dlg.tbl_routes.sortByColumn(11, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_routes, 0) == ["r_c", "r_a", "r_b"]

    # 5. 报警回放表：跨日时间戳排序、报后%数值排序
    dlg.tbl_alerts.sortByColumn(0, Qt.SortOrder.DescendingOrder)
    assert _col_texts(dlg.tbl_alerts, 2) == ["300014", "688556", "000795"]
    dlg.tbl_alerts.sortByColumn(7, Qt.SortOrder.AscendingOrder)
    assert _col_texts(dlg.tbl_alerts, 2) == ["688556", "000795", "300014"]

    # 6. 自动刷新保持当前排序列、方向与选中股票
    dlg.tbl_holdings.sortByColumn(6, Qt.SortOrder.DescendingOrder)
    dlg.tbl_holdings.selectRow(1)
    dlg.tbl_holdings.setCurrentCell(1, 1)
    app.processEvents()
    assert dlg.tbl_holdings.item(1, 1).text() == "300014"
    dlg._apply_payload(payload)
    app.processEvents()
    assert _col_texts(dlg.tbl_holdings, 1) == ["688371", "300014", "001965"]
    assert dlg.tbl_holdings.item(dlg.tbl_holdings.currentRow(), 1).text() == "300014"

    # 7. 排序状态持久化并在重开窗口后自动恢复
    dlg.close()
    flush_config_writer(timeout_sec=2.0)
    saved_sort = load_config_node("table_sort_state", {}, config_path=str(layout_p))
    assert saved_sort["holdings"] == [6, int(Qt.SortOrder.DescendingOrder.value)]
    assert saved_sort["routes"] == [11, int(Qt.SortOrder.DescendingOrder.value)]

    dlg2 = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=layout_p,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg2.show()
    app.processEvents()
    dlg2._apply_payload(payload)
    app.processEvents()
    assert _col_texts(dlg2.tbl_holdings, 1) == ["688371", "300014", "001965"]
    assert _col_texts(dlg2.tbl_routes, 0) == ["r_c", "r_a", "r_b"]

    # 8. 右键「恢复默认排序」清空排序状态并恢复原始行序
    dlg2._reset_table_default_sort(dlg2.tbl_holdings, "holdings")
    app.processEvents()
    assert dlg2.tbl_holdings.horizontalHeader().sortIndicatorSection() == -1
    assert _col_texts(dlg2.tbl_holdings, 1) == ["300014", "688371", "001965"]
    dlg2.close()
    flush_config_writer(timeout_sec=2.0)
    app.processEvents()


def test_command_center_dark_tooltip_card_style_wrapping_and_cleanup(tmp_path: Path):
    from PyQt6.QtCore import QEvent, QPoint
    from PyQt6.QtGui import QHelpEvent, QPalette
    from ats.ui.command_center_dialog import CommandCenterDialog
    from ats.ui.styles import flush_config_writer

    app = _get_qapp()
    layout_p = tmp_path / "cc_tooltip_layout.json"
    ev = MarketRegimeTrapEvaluator(root_dir=tmp_path, market_pulse_db=tmp_path / "mp.db")
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "sp")

    dlg = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=layout_p,
        evaluator=ev,
        ledger=ledger,
        auto_start_timer=False,
    )
    dlg.show()
    app.processEvents()

    # 1. QSS 与 Palette 暗色校验
    qss = dlg.styleSheet()
    assert "QToolTip" in qss
    assert "QMenu" in qss
    pal = dlg.palette()
    assert pal.color(QPalette.ColorRole.ToolTipBase).lightness() < 80
    assert pal.color(QPalette.ColorRole.ToolTipText).lightness() > 180

    # 2. filter 已安装到所有表格 viewport 与顶部按钮
    flt = getattr(dlg, "_tooltip_filter", None)
    assert flt is not None
    installed = set(flt._installed_ids)
    for w in (
        dlg.tbl_holdings.viewport(),
        dlg.tbl_buyable.viewport(),
        dlg.tbl_alerts.viewport(),
        dlg.tbl_convergence.viewport(),
        dlg.tbl_conv_emits.viewport(),
        dlg.btn_compact_cols,
    ):
        assert id(w) in installed

    long_hint = (
        "偏弱:破VWAP,盯明日开盘 [失效<10.50] "
        "hard_stop_loss_long_explanation_without_spaces_and_extra_details_for_wrapping_check_1234567890"
        " 连续普跌防御期严禁追高只做风控与反抽减仓确认"
    )
    raw_alert_msg = (
        "测试超长报警播报文案：广东鸿图(002101)触发风控警示，偏弱破VWAP且跌破支撑位，"
        "请严格执行止损纪律并避免盘中逆势抄底操作_" + ("A" * 60)
    )
    payload = {
        "regime": {
            "regime_light": "RED_DEFENSE",
            "regime_label": "🔴 主杀/诱多防御期",
            "recent3_big_gain": {"gap_down_rate": 0.45, "kill3_rate": 0.50, "avg_t1_close": -2.04},
            "action_guidance": "连续普跌/诱多主杀红灯：冻结追涨突破，仅保留持仓风控",
            "route_stats": [],
        },
        "holdings": [
            {
                "source_label": "交易记录",
                "code": "002101",
                "name": "广东鸿图",
                "buy_date": "2026-12-28",
                "cost_price": 11.02,
                "current_price": 10.21,
                "pnl_pct": -7.35,
                "max_pnl_pct": 4.2,
                "giveback_pct": 11.5,
                "status_code": "T0_LOCKED",
                "status_label": "🔒 今日T+0锁定",
                "action_hint": long_hint,
                "invalid_price": 10.50,
            },
        ],
        "buyable": {"allowed_count": 0, "blocked_count": 0, "rows": []},
        "alerts": [
            {
                "trade_date": "2026-12-28",
                "ts": 1766900000.0,
                "time_str": "14:55:00",
                "source": "潮汐捕手",
                "code": "002101",
                "name": "广东鸿图",
                "priority_tier": "P0_PROTECT",
                "trigger_price": 10.50,
                "live_price": 10.21,
                "post_pct": -2.76,
                "delivery_status": "DELIVERED",
                "voice_text": raw_alert_msg,
            },
        ],
    }
    dlg._apply_payload(payload)
    app.processEvents()

    # 3. 持仓表悬停触发 DarkTipCard，自动换行且宽度受控
    vp_h = dlg.tbl_holdings.viewport()
    idx_h = dlg.tbl_holdings.model().index(0, 9)
    rect_h = dlg.tbl_holdings.visualRect(idx_h)
    pos_h = rect_h.center()
    gpos_h = vp_h.mapToGlobal(pos_h)
    ev_h = QHelpEvent(QEvent.Type.ToolTip, pos_h, gpos_h)
    assert flt.eventFilter(vp_h, ev_h) is True
    card = flt._tip_card
    assert card is not None and card.isVisible() is True
    assert card.width() <= 480
    assert card.height() >= 80
    assert "#4dd0e1" in card._body.text()
    assert "002101 广东鸿图" in card._body.text()

    # 4. 报警表悬停触发 DarkTipCard，且右键复制播报文案仍取原始纯文案
    vp_a = dlg.tbl_alerts.viewport()
    idx_a = dlg.tbl_alerts.model().index(0, 9)
    rect_a = dlg.tbl_alerts.visualRect(idx_a)
    pos_a = rect_a.center()
    gpos_a = vp_a.mapToGlobal(pos_a)
    ev_a = QHelpEvent(QEvent.Type.ToolTip, pos_a, gpos_a)
    assert flt.eventFilter(vp_a, ev_a) is True
    assert card.isVisible() is True
    assert card.width() <= 480
    assert card.height() >= 80

    menu = dlg._build_alerts_context_menu(0)
    assert menu is not None
    copy_act = [a for a in menu.actions() if "复制播报文案" in a.text()][0]
    copy_act.trigger()
    assert app.clipboard().text() == raw_alert_msg

    # 5. hide / close 自动隐藏与清理卡片
    dlg.hide()
    app.processEvents()
    assert card.isVisible() is False

    dlg.show()
    app.processEvents()
    assert flt.eventFilter(vp_h, QHelpEvent(QEvent.Type.ToolTip, pos_h, gpos_h)) is True
    assert card.isVisible() is True
    dlg.close()
    app.processEvents()
    assert flt._tip_card is None
    assert card.isVisible() is False
    flush_config_writer(timeout_sec=2.0)
