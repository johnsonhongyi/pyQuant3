# -*- coding: utf-8 -*-
import gzip
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from ats.fusion.hot_pool import HotPoolCalibratedConfig, HotPoolState, SectorPulseEngine, StockSeatState
from ats.fusion.iteration import _atomic_json, settle_pending_iterations
from ats.fusion.replay import ReplayConfig, ReplayResult
from linkage_storage import _prune_migration_backups
from signal_message_queue import SignalMessage, SignalMessageQueue
from trading_kernel.engine.strategy_self_evolution import StrategySelfEvolution, normalize_signal_timestamp
from trading_logger import TradingLogger


def _ts(day: str, hm: str) -> float:
    return time.mktime(time.strptime(f"{day} {hm}", "%Y-%m-%d %H:%M"))


def test_strategy_self_evolution_dedup_cleanup_and_settlement(tmp_path):
    db_path = tmp_path / "trading_signals.db"
    sse = StrategySelfEvolution(db_path)

    # 1. 同日同股同 setup 仅写入 1 条（含纯 HH:MM:SS 脏格式自动补日期）
    assert sse.record_signal("2026-11-24 10:00:00", "603602", "纵横通信", "MINED_MA5_BREAKOUT_BUY", 11.04, 78.0) is True
    assert sse.record_signal("2026-11-24 10:00:15", "603602", "纵横通信", "MINED_MA5_BREAKOUT_BUY", 11.04, 78.0) is False
    # 跨日允许新写入
    assert sse.record_signal("2026-11-25 10:05:00", "603602", "纵横通信", "MINED_MA5_BREAKOUT_BUY", 11.50, 82.0) is True

    # 模拟旧库历史残留脏数据（含无日期 timestamp='10:00:00' 重复行）
    with sqlite3.connect(db_path) as conn:
        for i in range(5):
            conn.execute(
                """INSERT INTO signal_performance_journal
                   (timestamp, code, name, setup, mining_score, entry_price, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)""",
                ("10:00:00", "000001", "平安银行", "MINED_MA5_BREAKOUT_BUY", 80.0, 10.0, f"2026-11-20 10:00:0{i}"),
            )
        conn.commit()

    clean_res = sse.cleanup_duplicates(vacuum=False)
    assert clean_res["before_rows"] == 7
    assert clean_res["after_rows"] == 3
    assert clean_res["deleted_rows"] == 4

    # 2. 渐进结算：2026-11-24 仅满 T+1 -> T1_EVALUATED；2026-11-20 满 T+3 -> EVALUATED
    def fake_lookup(code, trade_date, today):
        if code == "000001" and trade_date == "2026-11-20":
            return {"t1_high": 10.5, "t1_close": 10.3, "t3_high": 10.8, "t3_close": 10.6}
        if code == "603602" and trade_date == "2026-11-24":
            return {"t1_high": 11.30, "t1_close": 11.20}
        return None

    settle_res = sse.settle_pending_signals(price_lookup=fake_lookup, today="2026-11-26")
    assert settle_res["settled_full"] == 1
    assert settle_res["settled_t1"] == 1

    stats = sse.evaluate_strategy_win_rates(sample_size=50, ttl_sec=0.0)
    info = stats["MINED_MA5_BREAKOUT_BUY"]
    assert info["total_count"] == 2
    assert info["win_count"] == 2
    assert info["win_rate"] == 1.0
    assert info["t3_avg_pnl_pct"] == 6.0


def test_normalize_signal_timestamp_fallback():
    d, full = normalize_signal_timestamp("10:00:00", "2026-11-20 09:59:00")
    assert d == "2026-11-20"
    assert full == "2026-11-20 10:00:00"


def test_build_local_price_lookup_never_uses_late_minute_cache_for_old_trade_date(tmp_path, monkeypatch):
    """回归防线：信号日早于分钟缓存起始日时，严禁将几个月后分钟缓存首日误判为 T+1。"""
    import types
    import pandas as pd
    from trading_kernel.engine.strategy_self_evolution import build_local_price_lookup

    class FakeDayReplay:
        def __init__(self, config=None):
            self.cache = {
                "002086": np.array(
                    [(_ts("2026-11-06", "15:00"), 4.13, 4.13)],
                    dtype=[("time", "i8"), ("high", "f8"), ("close", "f8")],
                )
            }

    monkeypatch.setattr("ats.fusion.replay.DayReplay", FakeDayReplay)
    fake_tdx = types.SimpleNamespace(
        get_tdx_Exp_day_to_df=lambda code, dl=240: pd.DataFrame(
            {"high": [1.80, 1.81, 1.84, 1.81], "close": [1.77, 1.80, 1.78, 1.81]},
            index=pd.Index(["2026-07-28", "2026-07-29", "2026-07-30", "2026-07-31"], name="date"),
        )
    )
    monkeypatch.setitem(__import__("sys").modules, "JSONData.tdx_data_Day", fake_tdx)

    lookup = build_local_price_lookup(str(tmp_path))
    res = lookup("002086", "2026-07-28", "2026-11-26")
    assert res is not None
    assert res["t1_close"] == 1.80
    assert res["t3_close"] == 1.81


def test_settle_pending_iterations_backfills_next_day_and_marks_stale_running(tmp_path):
    out_root = tmp_path / "fusion_iterations"
    day = "2026-11-24"
    next_day = "2026-11-25"

    # 1. 构造一个当日收盘时未结算（next_day=None）的完整迭代目录
    run_dir = out_root / "20261124_150500_abc1234567"
    run_dir.mkdir(parents=True)
    old_summary = {
        "day": day, "next_day": None, "candidates": 1, "observations_before_1445": 1,
        "outcome_samples": 0, "false_positive_count": 0, "false_positive_rate": None,
        "opportunity_count": 0, "detected_opportunities": 0, "miss_rate": None,
        "focus_selection": {"limit": 10, "outcome_samples": 0},
        "focus": {"000568": {"first_observation": None, "points": []}},
        "production_compare": {"available": False},
    }
    artifact = {
        "schema": 1,
        "summary": old_summary,
        "result": {
            "day": day,
            "records": [{
                "code": "000568", "ts": _ts(day, "10:00"), "time": "10:00",
                "entry": 10.0, "pct": 1.0, "tier": 2, "veto": "",
                "patterns": ["逆势收复启动"],
                "reclaim_detail": {"vol_ratio": 1.2},
            }],
            "meta": {"initial_candidate_codes": ["000568"], "candidate_activation": {}, "focus_trace": {}, "market_codes": 1},
        },
    }
    _atomic_json(str(run_dir / f"{day}.json.gz"), artifact, compressed=True)
    _atomic_json(str(run_dir / "manifest.json"), {
        "schema": 1, "run_id": run_dir.name, "status": "complete",
        "days": [day], "completed": [{"day": day, "file": f"{day}.json.gz", "summary": old_summary}],
    })

    # 2. 构造一个空跑残留的僵尸 running 目录（修改时间设成 48h 前）
    stale_dir = out_root / "20261117_150616_stale00001"
    stale_dir.mkdir(parents=True)
    stale_mf = stale_dir / "manifest.json"
    _atomic_json(str(stale_mf), {"schema": 1, "run_id": stale_dir.name, "status": "running", "completed": []})
    old_mtime = time.time() - 48 * 3600
    os.utime(stale_mf, (old_mtime, old_mtime))

    class FakeReplay:
        def __init__(self):
            self.cfg = ReplayConfig(persist_context=False, use_production_history=False)
            self.cache = {
                "000568": np.array(
                    [(_ts(d, hm) - 60, px) for d, px in ((day, 10.0), (next_day, 10.5))
                     for hm in ("09:57", "10:00", "14:57", "15:00")],
                    dtype=[("time", "i8"), ("close", "f8")],
                )
            }

        def days(self):
            return [day, next_day]

        def _prev_close(self, code, d):
            return 10.0

    rp = FakeReplay()
    res = settle_pending_iterations(output_root=str(out_root), replay=rp, mark_stale_running_hours=12.0)
    assert len(res["settled_days"]) == 1
    assert res["settled_days"][0]["day"] == day
    assert res["settled_days"][0]["next_day"] == next_day
    assert res["settled_days"][0]["outcome_samples"] == 1
    assert stale_dir.name in res["marked_aborted"]

    # 幂等重跑不再重复结算
    res2 = settle_pending_iterations(output_root=str(out_root), replay=rp, mark_stale_running_hours=12.0)
    assert res2["settled_days"] == []
    assert res2["marked_aborted"] == []

    # 核对磁盘回写内容
    mf = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert mf["completed"][0]["summary"]["next_day"] == next_day
    assert mf["completed"][0]["summary"]["outcome_samples"] == 1
    assert mf["completed"][0]["summary"]["production_compare"] == {"available": False}


def test_hot_pool_noise_suppression_demote_silent_and_rearm_once(monkeypatch):
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: True)
    cfg = HotPoolCalibratedConfig()
    engine = SectorPulseEngine(config=cfg, sector_map={"600137": "半导体"})
    hp = HotPoolState(config=cfg, sector_engine=engine)
    hp.current_trade_date = "2026-11-26"
    sent = []
    hp.alert_callback = lambda code, name, msg: sent.append((code, msg)) or True

    st = StockSeatState(code="600137", trade_date="2026-11-26", seat="TREND_WATCH", primary_sector="industry:半导体", price=10.0, watch_score=85.0)
    base_ts = _ts("2026-11-26", "10:00")

    # 1. DEMOTED_TO_TREND 应记录 alerts_log，但静音不投递
    hp._emit_alert("DEMOTED_TO_TREND", st, base_ts, "leader_surpassed", 10.0, pulse_id="1")
    assert len(sent) == 0
    assert hp.alerts_log[-1]["notification_suppressed"] == "non_actionable_transition"

    # 2. REARMED 首次允许投递，第二次（即使换 pulse_id）被当日冷却拦截
    hp._emit_alert("REARMED", st, base_ts + 10, "reclaim_1", 10.1, pulse_id="1_0")
    hp._emit_alert("REARMED", st, base_ts + 20, "reclaim_2", 10.2, pulse_id="1_1")
    assert len(sent) == 1
    assert hp.alerts_log[-1]["notification_suppressed"] == "rearm_cooldown"

    # 3. 核验反序列化后冷却计数保持有效
    data = hp.to_dict()
    hp2 = HotPoolState.from_dict(data)
    sent2 = []
    hp2.alert_callback = lambda code, name, msg: sent2.append((code, msg)) or True
    hp2._emit_alert("REARMED", st, base_ts + 1000, "reclaim_3", 10.3, pulse_id="1_2")
    assert len(sent2) == 0


def test_trading_logger_throttle_and_cleanup_old_history(tmp_path):
    db_path = tmp_path / "trading_signals.db"
    tl = TradingLogger(str(db_path))

    # 插入超过 60 天的刷屏历史与近 5 天的保留记录
    old_day = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    recent_day = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    with sqlite3.connect(db_path) as conn:
        for idx in range(10):
            conn.execute(
                "INSERT INTO live_signal_history (timestamp, code, name, price, action, reason) VALUES (?, ?, ?, ?, ?, ?)",
                (f"{old_day} 10:0{idx}:00", "600001", "浦发银行", 10.0 + idx * 0.01, "ALERT", "高频测试"),
            )
        for idx in range(4):
            conn.execute(
                "INSERT INTO live_signal_history (timestamp, code, name, price, action, reason) VALUES (?, ?, ?, ?, ?, ?)",
                (f"{recent_day} 10:0{idx}:00", "600001", "浦发银行", 11.0 + idx * 0.01, "ALERT", "近期测试"),
            )
        conn.commit()

    dry = tl.cleanup_live_signal_history(keep_full_days=60, dry_run=True)
    assert dry["deleted_rows"] == 8  # 旧 10 条仅留首尾 2 条

    applied = tl.cleanup_live_signal_history(keep_full_days=60, dry_run=False)
    assert applied["deleted_rows"] == 8
    assert applied["after_rows"] == 6  # 旧 2 + 近 4


def test_signal_message_queue_normalizes_short_timestamp(tmp_path, monkeypatch):
    monkeypatch.setattr("signal_message_queue.DB_FILE", str(tmp_path / "ss.db"))
    SignalMessageQueue._instance = None
    q = SignalMessageQueue()
    msg = SignalMessage(
        priority=10,
        timestamp="10:15:30",
        code="000001",
        name="平安银行",
        signal_type="ALERT",
        source="test",
        reason="测试补全日期",
        score=80.0,
    )
    q.push(msg)
    assert len(msg.timestamp) == 19
    assert msg.timestamp.endswith("10:15:30")
    SignalMessageQueue._instance = None


def test_prune_migration_backups_keeps_latest_three(tmp_path):
    local = tmp_path / "system_linkage.sqlite3"
    local.write_bytes(b"main")
    files = []
    for i in range(6):
        p = tmp_path / f"system_linkage.sqlite3.migration-backup-10000{i}.sqlite3"
        p.write_bytes(b"bak")
        ts = time.time() - (10 - i) * 60
        os.utime(p, (ts, ts))
        files.append(p)

    removed = _prune_migration_backups(local, keep=3)
    assert removed == 3
    remaining = sorted(p.name for p in tmp_path.glob("system_linkage.sqlite3.migration-backup-*.sqlite3"))
    assert len(remaining) == 3
    assert remaining == sorted(p.name for p in files[-3:])


def test_dispatch_tk_cli_normal_args_returns_none():
    from tools.db_hygiene_and_settlement import dispatch_tk_cli
    assert dispatch_tk_cli([]) is None
    assert dispatch_tk_cli(["--background", "-test"]) is None


def test_dispatch_tk_cli_hygiene_dry_run_and_quick_clean(tmp_path, capsys):
    from tools.db_hygiene_and_settlement import dispatch_tk_cli
    db_path = tmp_path / "trading_signals.db"
    sse = StrategySelfEvolution(db_path)
    with sqlite3.connect(db_path) as conn:
        for i in range(3):
            conn.execute(
                """INSERT INTO signal_performance_journal
                   (timestamp, code, name, setup, mining_score, entry_price, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'PENDING')""",
                (f"2026-11-24 10:00:0{i}", "603602", "纵横通信", "MINED_MA5_BREAKOUT_BUY", 80.0, 11.0),
            )
        conn.commit()
    TradingLogger(str(db_path))  # 确保 live_signal_history 表存在

    rc_dry = dispatch_tk_cli(["--db-hygiene", "--root", str(tmp_path), "--dry-run", "--skip-iterations"])
    assert rc_dry == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["mode"] == "dry-run"
    assert out_dry["signal_performance_journal"]["estimated_delete_rows"] == 2

    rc_clean = dispatch_tk_cli(["--hygiene-clean", "--root", str(tmp_path), "--skip-iterations"])
    assert rc_clean == 0
    out_clean = json.loads(capsys.readouterr().out)
    assert out_clean["mode"] == "apply"
    assert out_clean["signal_performance_journal"]["cleanup"]["deleted_rows"] == 2
    assert "trading_signals_db_vacuum" in out_clean


def test_hygiene_vacuum_graceful_skip_when_db_locked(tmp_path, monkeypatch):
    from tools import db_hygiene_and_settlement as dhs
    db_path = tmp_path / "trading_signals.db"
    StrategySelfEvolution(db_path)
    TradingLogger(str(db_path))

    orig_connect = sqlite3.connect

    class LockedVacuumConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args, **kwargs):
            if "VACUUM" in str(sql).upper():
                raise sqlite3.OperationalError("database is locked")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, item):
            return getattr(self._real, item)

        def __enter__(self):
            self._real.__enter__()
            return self

        def __exit__(self, *args):
            return self._real.__exit__(*args)

    def fake_connect(target, *args, **kwargs):
        real = orig_connect(target, *args, **kwargs)
        if not str(target).startswith("file:") and str(target) == str(db_path) and kwargs.get("timeout") == 5.0:
            return LockedVacuumConn(real)
        return real

    monkeypatch.setattr(dhs.sqlite3, "connect", fake_connect)
    res = dhs.run_hygiene_and_settlement(str(tmp_path), apply=True, vacuum=True, skip_iterations=True)
    assert res["trading_signals_db_vacuum"]["skipped"] is True
    assert res["trading_signals_db_vacuum"]["reason"] == "database_locked_by_running_process"


def test_hygiene_prunes_signal_strategy_and_trading_history_and_truncates_db(tmp_path):
    from datetime import timedelta
    from tools.db_hygiene_and_settlement import run_hygiene_and_settlement

    ts_db = tmp_path / "trading_signals.db"
    ss_db = tmp_path / "signal_strategy.db"
    StrategySelfEvolution(ts_db)
    TradingLogger(str(ts_db))

    old_day = (datetime.now() - timedelta(days=120)).strftime("%Y-%m-%d")
    very_old_day = (datetime.now() - timedelta(days=240)).strftime("%Y-%m-%d")
    recent_day = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")

    with sqlite3.connect(ts_db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        # 插入大量旧历史填充体积（复用 TradingLogger 已建好的真实表结构）
        pad = "X" * 1024
        conn.executemany(
            "INSERT INTO signal_history (date, code, name, price, action, reason, indicators, resample) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(old_day, f"60{i:04d}", "测试", 10.0, "BUY", "old", pad, "d") for i in range(600)],
        )
        conn.execute(
            "INSERT INTO signal_history (date, code, name, price, action, reason, indicators, resample) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (recent_day, "600001", "近期", 12.0, "BUY", "recent", "ok", "d"),
        )
        conn.executemany(
            "INSERT INTO selection_history (date, code, name, score, resample) VALUES (?, ?, ?, ?, ?)",
            [(old_day, f"00{i:04d}", "旧选股", 70.0, "d") for i in range(200)] + [(recent_day, "000001", "新选股", 85.0, "d")],
        )
        conn.executemany(
            "INSERT INTO live_signal_history (timestamp, code, name, price, action, reason) VALUES (?, ?, ?, ?, ?, ?)",
            [(f"{very_old_day} 10:00:00", "600001", "极旧", 9.0, "ALERT", pad) for _ in range(50)],
        )
        # 永久保留表：即使日期很旧也绝不能删除
        conn.execute("INSERT INTO trade_records (buy_date, code, buy_price) VALUES (?, ?, ?)", (very_old_day, "600519", 1400.0))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    with sqlite3.connect(ss_db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS signal_message (
                id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT, code TEXT, name TEXT,
                signal_type TEXT, source TEXT, reason TEXT, created_date TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mock_trade_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, code TEXT, action TEXT, price REAL
            )
            """
        )
        conn.execute("CREATE TABLE IF NOT EXISTS follow_record (id INTEGER PRIMARY KEY, code TEXT)")
        conn.execute("INSERT INTO follow_record (id, code) VALUES (1, '600519')")
        pad = "Y" * 1024
        conn.executemany(
            "INSERT INTO signal_message (timestamp, code, name, signal_type, source, reason, created_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(f"{old_day} 10:00:00", "600001", "旧消息", "ALERT", "test", pad, old_day) for _ in range(600)],
        )
        conn.execute(
            "INSERT INTO signal_message (timestamp, code, name, signal_type, source, reason, created_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"{recent_day} 10:00:00", "600001", "新消息", "open_is_low", "test", "keep", recent_day),
        )
        conn.executemany(
            "INSERT INTO mock_trade_log (date, code, action, price) VALUES (?, ?, ?, ?)",
            [(old_day, "600001", "BUY", 10.0) for _ in range(100)] + [(recent_day, "600001", "BUY", 11.0)],
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    dry = run_hygiene_and_settlement(str(tmp_path), apply=False, keep_days=60, skip_iterations=True)
    assert dry["signal_history_prune"]["older_rows"] == 600
    assert dry["selection_history_prune"]["older_rows"] == 200
    assert dry["live_signal_history_hard_prune"]["older_rows"] == 50
    assert dry["signal_message_prune"]["older_rows"] == 600
    assert dry["mock_trade_log_prune"]["older_rows"] == 100

    res = run_hygiene_and_settlement(str(tmp_path), apply=True, vacuum=True, keep_days=60, skip_iterations=True)
    assert res["signal_history_prune"]["deleted_rows"] == 600
    assert res["selection_history_prune"]["deleted_rows"] == 200
    assert res["live_signal_history"]["deleted_rows"] + res["live_signal_history_hard_prune"]["deleted_rows"] == 50
    assert res["signal_message_prune"]["deleted_rows"] == 600
    assert res["mock_trade_log_prune"]["deleted_rows"] == 100
    assert res["trading_signals_db_vacuum"]["after_mb"] < res["trading_signals_db_vacuum"]["before_mb"]
    assert res["signal_strategy_db_vacuum"]["after_mb"] < res["signal_strategy_db_vacuum"]["before_mb"]
    assert "unreclaimed_tail_mb" not in res["trading_signals_db_vacuum"]
    assert "unreclaimed_tail_mb" not in res["signal_strategy_db_vacuum"]
    # 验证进程内 SQLiteConnectionManager 的 WAL+mmap 句柄已主动释放，绝不产生自锁
    from db_utils import SQLiteConnectionManager
    norm_ts = os.path.normcase(os.path.abspath(str(ts_db)))
    assert all(
        os.path.normcase(os.path.abspath(str(getattr(m, "db_path", k)))) != norm_ts
        for k, m in SQLiteConnectionManager._instances.items()
    )

    # 验证核心表数据 100% 完整保留，近期记录完好
    with sqlite3.connect(ts_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM trade_records").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM signal_history").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM selection_history").fetchone()[0] == 1
    with sqlite3.connect(ss_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM follow_record").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM signal_message").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM mock_trade_log").fetchone()[0] == 1
