# -*- coding: utf-8 -*-
import time
from datetime import datetime

from ats.unified_signal_ledger import (
    UnifiedSignalLedger,
    classify_signal_tier,
    evaluate_post_entry_exit_advice,
)
from trading_kernel.core.signal import StrategySignal
from trading_kernel.engine.decision_engine import decide


def _mk_signal(code="000001", price=10.0, signal_type="ALERT", action="SELL", raw_reason="", request_id=""):
    return StrategySignal(
        code=code,
        name="测试股",
        signal_type=signal_type,
        ts="2026-11-26 09:30:05",
        price=price,
        source="test_strategy",
        features={
            "action": action,
            "raw_reason": raw_reason,
            "request_id": request_id,
            "priority": 60.0,
            "sector_heat": 30.0,
            "pct_diff": 1.0,
            "dff": 1.5,
            "hits": 2.0,
            "ma5d": 9.8,
            "ma10d": 9.6,
            "ma60d": 9.2,
            "sws": 9.6,
            "swl": 9.8,
        },
    )


def test_decision_engine_never_misclassifies_auto_sell_as_manual_override():
    # 普通策略信号带 action="SELL" 但无手工标记 -> 绝不能进入 MANUAL_OVERRIDE
    auto_sig = _mk_signal(signal_type="ALERT", action="SELL", raw_reason="普通策略测试")
    intent = decide(auto_sig, "IN_TRADE")
    assert intent.reason.regime != "MANUAL_OVERRIDE"

    # 真实手工平仓（signal_type="手工平仓" 或 request_id 以 MANUAL_ 开头）-> 必须允许绿色通道
    manual_sig = _mk_signal(signal_type="手工平仓", action="SELL", raw_reason="操盘手手工平仓")
    m_intent = decide(manual_sig, "IN_TRADE")
    assert m_intent.reason.regime == "MANUAL_OVERRIDE"
    assert m_intent.action == "SELL"

    manual_req = _mk_signal(signal_type="ALERT", action="REDUCE", request_id="MANUAL_000001_123")
    r_intent = decide(manual_req, "IN_TRADE")
    assert r_intent.reason.regime == "MANUAL_OVERRIDE"
    assert r_intent.action == "REDUCE"


def test_classify_signal_tier_redlist_blacklist_and_fusion_veto():
    # 1. P0 保护组：逃顶与卖出
    assert classify_signal_tier("top_signal")[0] == "P0_PROTECT"
    assert classify_signal_tier("bull_trap_exit")[0] == "P0_PROTECT"
    assert classify_signal_tier("ALERT", action="卖出")[0] == "P0_PROTECT"

    # 2. P1 实证红榜
    assert classify_signal_tier("strong_auction_open")[0] == "P1_ACTION"
    assert classify_signal_tier("open_is_low")[0] == "P1_ACTION"
    assert classify_signal_tier("low_open_breakout")[0] == "P1_ACTION"
    assert classify_signal_tier("BREAKOUT_STAR")[0] == "P1_ACTION"

    # 3. P2 实证黑榜
    t, r = classify_signal_tier("gap_up")
    assert t == "P2_WATCH" and r == "empirical_blacklist"
    t2, r2 = classify_signal_tier("pullback_upper")
    assert t2 == "P2_WATCH" and r2 == "empirical_blacklist"

    # 4. FusionShadow 硬否决前移：非持仓拦截水下诱多/退潮期
    t3, r3 = classify_signal_tier("open_is_low", fusion_veto_reason="均线空头排列下行(3V低于10V·水下诱多禁止赌博)", is_holding=False)
    assert t3 == "P2_WATCH" and r3.startswith("fusion_veto:")
    # 持仓股风控/卖出不受抑制
    t4, _ = classify_signal_tier("ALERT", action="SELL", fusion_veto_reason="均线空头排列下行", is_holding=True)
    assert t4 == "P0_PROTECT"


def test_evaluate_post_entry_exit_advice_t1_and_exit_rules():
    # 1. T+0 锁定禁止卖出
    r0 = evaluate_post_entry_exit_advice("000001", 10.0, 9.5, days_held=0, hhmm_int=1400)
    assert r0["action"] == "HOLD" and r0["reason"] == "t1_locked_same_day"

    # 2. 09:30~09:44 开盘防盲目割肉保护窗（微亏 -1.5% 保持观望）
    r_open = evaluate_post_entry_exit_advice("000001", 10.0, 9.85, days_held=1, hhmm_int=932)
    assert r_open["action"] == "HOLD" and r_open["reason"] == "open_volatility_guard_0930_0945"

    # 3. 极端硬止损（<= -3.5%）即使在早盘立即保护
    r_hard = evaluate_post_entry_exit_advice("000001", 10.0, 9.60, days_held=1, hhmm_int=935)
    assert r_hard["action"] == "STOP_LOSS" and r_hard["priority"] == "P0_PROTECT"

    # 4. 09:45~10:15 高开 >=3% 后跌破 VWAP 触发止盈
    r_hi = evaluate_post_entry_exit_advice(
        "000001", 10.0, 10.20, open_price=10.35, vwap=10.28, prev_close=10.0, days_held=1, hhmm_int=955
    )
    assert r_hi["action"] == "TAKE_PROFIT" and r_hi["reason"] == "high_open_break_vwap_tp"

    # 5. 浮盈 >= 10% 后回撤超 35% 触发移动追踪止盈
    r_trail = evaluate_post_entry_exit_advice(
        "000001", 10.0, 10.70, max_high_since_entry=11.40, days_held=1, hhmm_int=1330
    )
    assert r_trail["action"] == "TAKE_PROFIT" and r_trail["reason"] == "trailing_tp_high_gain"

    # 6. 浮盈 >= 5% 后跌回 <= +1% 保本止盈
    r_be = evaluate_post_entry_exit_advice(
        "000001", 10.0, 10.08, max_high_since_entry=10.60, days_held=1, hhmm_int=1400
    )
    assert r_be["action"] == "TAKE_PROFIT" and r_be["reason"] == "breakeven_protect_tp"

    # 7. T+2 14:30 后仍未脱离成本（< +1.5%）触发时间止损
    r_time = evaluate_post_entry_exit_advice("000001", 10.0, 10.05, days_held=2, hhmm_int=1435)
    assert r_time["action"] == "TIME_STOP" and r_time["reason"] == "t2_stagnation_time_stop"


def test_unified_ledger_atomic_claim_spool_and_ingest(tmp_path):
    db_file = tmp_path / "unified_ledger.db"
    ledger_tk = UnifiedSignalLedger(db_path=db_file, spool_dir=tmp_path / "spool")
    ledger_ats = UnifiedSignalLedger(db_path=db_file, spool_dir=tmp_path / "spool")
    t0 = 1795658400.0

    # 1. 跨进程同股同语义同渠道抢占：首次 True，冷却内二次 False，不同渠道互不阻断
    assert ledger_tk.claim_alert("600519", "hp:REARMED", "voice", "TK", ttl_sec=300.0, trade_date="2026-11-26", now_ts=t0) is True
    assert ledger_ats.claim_alert("600519", "hp:REARMED", "voice", "ATS", ttl_sec=300.0, trade_date="2026-11-26", now_ts=t0 + 10.0) is False
    assert ledger_ats.claim_alert("600519", "hp:REARMED", "toast", "ATS", ttl_sec=300.0, trade_date="2026-11-26", now_ts=t0 + 10.0) is True
    # TTL 过期后重新允许抢占
    assert ledger_ats.claim_alert("600519", "hp:REARMED", "voice", "ATS", ttl_sec=300.0, trade_date="2026-11-26", now_ts=t0 + 305.0) is True

    # 2. 独占 Spool 追加与幂等归并
    ev = {
        "event_id": "tk:600519:open_is_low:1",
        "trade_date": "2026-11-26",
        "ts": t0,
        "source": "live_strategy",
        "code": "600519",
        "name": "贵州茅台",
        "route_id": "live_strategy:open_is_low",
        "signal_kind": "open_is_low",
        "priority_tier": "P1_ACTION",
        "price": 1500.0,
    }
    assert ledger_tk.append_spool_event("tk", ev) is True
    assert ledger_tk.append_spool_event("tk", ev) is True  # 重复写同一 event_id
    res1 = ledger_ats.ingest_spools()
    assert res1["inserted"] == 1
    assert res1["duplicates"] == 1
    res2 = ledger_ats.ingest_spools()
    assert res2["inserted"] == 0


def test_unified_ledger_primary_stock_cards_scorecard_and_throttled_ingest(tmp_path):
    db_file = tmp_path / "unified_ledger.db"
    spool_dir = tmp_path / "spool"
    ledger = UnifiedSignalLedger(db_path=db_file, spool_dir=spool_dir)
    t0 = 1795658400.0

    # 制造多只股票多源事件（同股聚合为一票一主卡，保留共振标签与最高优先级）
    events = [
        {
            "event_id": "tk:600001:open_is_low:1",
            "trade_date": "2026-11-26",
            "ts": t0,
            "source": "live_strategy",
            "code": "600001",
            "name": "龙头甲",
            "route_id": "live_strategy:open_is_low",
            "signal_kind": "open_is_low",
            "priority_tier": "P1_ACTION",
            "price": 12.10,
            "detail": {"reason": "开盘即最低买点"},
        },
        {
            "event_id": "ats:600001:top_signal:2",
            "trade_date": "2026-11-26",
            "ts": t0 + 60.0,
            "source": "ats_hot_pool",
            "code": "600001",
            "name": "龙头甲",
            "route_id": "ats:top_signal",
            "signal_kind": "top_signal",
            "priority_tier": "P0_PROTECT",
            "price": 12.60,
            "detail": {"reason": "顶部风险保护"},
        },
        {
            "event_id": "tk:000002:gap_up:1",
            "trade_date": "2026-11-26",
            "ts": t0 + 10.0,
            "source": "live_strategy",
            "code": "000002",
            "name": "杂毛乙",
            "route_id": "live_strategy:gap_up",
            "signal_kind": "gap_up",
            "priority_tier": "P2_WATCH",
            "price": 8.40,
            "detail": {"tier_reason": "empirical_blacklist"},
        },
        {
            "event_id": "tk:300003:AUCTION_SNIPER:1",
            "trade_date": "2026-11-26",
            "ts": t0 + 20.0,
            "source": "live_strategy",
            "code": "300003",
            "name": "狙击丙",
            "route_id": "funnel:auction_sniper",
            "signal_kind": "AUCTION_SNIPER",
            "priority_tier": "P1_ACTION",
            "price": 21.50,
            "detail": {"reason": "09:25竞价狙击"},
        },
    ]
    for ev in events:
        assert ledger.append_spool_event("tk", ev) is True

    # 创建一份 15 天前的旧 spool，验证只清理超期旧文件并保留当日 spool
    old_spool = spool_dir / "spool_tk_2026-11-01.jsonl"
    old_spool.write_text("", encoding="utf-8")
    today_str = time.strftime("%Y-%m-%d", time.localtime(t0))
    cur_spool = spool_dir / f"spool_tk_{today_str}.jsonl"
    assert cur_spool.exists()

    ing1 = ledger.ingest_spools_throttled(min_interval_sec=30.0, prune_older_days=7, now_ts=t0)
    assert ing1["skipped"] == 0
    assert ing1["inserted"] == 4
    assert ing1["pruned"] == 1
    assert not old_spool.exists()
    assert cur_spool.exists()

    # 节流期内再次归并应跳过
    ing2 = ledger.ingest_spools_throttled(min_interval_sec=30.0, now_ts=t0 + 5.0)
    assert ing2["skipped"] == 1

    # 未传 trade_date 时自动取最新日期 2026-11-26
    dto_all = ledger.query_primary_stock_cards()
    assert dto_all["trade_date"] == "2026-11-26"
    assert dto_all["total_events"] == 4
    assert dto_all["total_stocks"] == 3
    cards = dto_all["cards"]
    assert [c["code"] for c in cards] == ["600001", "300003", "000002"]
    assert cards[0]["priority_tier"] == "P0_PROTECT"
    assert cards[0]["event_count"] == 2
    assert set(cards[0]["confluence_badges"]) == {"open_is_low", "top_signal"}
    assert "顶部风险保护" in cards[0]["summary"]

    dto_p1 = ledger.query_primary_stock_cards(tier_filter="P1_ONLY")
    assert [c["code"] for c in dto_p1["cards"]] == ["300003"]

    # 写入 scorecard 并验证排序输出
    import sqlite3
    with sqlite3.connect(str(db_file)) as conn:
        conn.executemany(
            """
            INSERT INTO route_scorecard
            (route_id, window_days, sample_count, win_rate, avg_t1_high_pct, avg_t1_close_pct,
             avg_t3_close_pct, profit_factor, recommended_tier, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("live_strategy:gap_up", 14, 28, 0.357, 1.1, -2.48, -2.83, 0.55, "P2_WATCH", "2026-11-26T15:10:00"),
                ("live_strategy:open_is_low", 14, 26, 0.615, 4.2, 1.60, 2.76, 1.38, "P1_ACTION", "2026-11-26T15:10:00"),
                ("live_strategy:top_signal", 14, 15, 0.300, 0.5, -1.20, -2.82, 0.40, "P0_PROTECT", "2026-11-26T15:10:00"),
            ],
        )
        conn.commit()

    sc = ledger.query_route_scorecard()
    assert [r["route_id"] for r in sc] == [
        "live_strategy:top_signal",
        "live_strategy:open_is_low",
        "live_strategy:gap_up",
    ]


def test_inspect_positions_for_exit_alerts_t1_and_cooldown(tmp_path):
    from ats.unified_signal_ledger import inspect_positions_for_exit_alerts

    ledger = UnifiedSignalLedger(
        db_path=tmp_path / "unified_ledger.db",
        spool_dir=tmp_path / "spool",
    )
    t0 = 1795658400.0
    today = "2026-11-26"

    positions = {
        # 1. T+0 当日买入：必须严格锁定，绝不误报
        "000001": {
            "code": "000001",
            "name": "当日新仓",
            "entry_price": 10.0,
            "entry_date": "2026-11-26",
            "shares": 1000,
            "current_price": 9.40,
        },
        # 2. T+1 隔日仓，高开 >=3% 后跌破 VWAP：09:55 触发 P0 TAKE_PROFIT
        "600519": {
            "code": "600519",
            "name": "隔日强势股",
            "entry_price": 100.0,
            "entry_date": "2026-11-25",
            "shares": 500,
            "current_price": 102.0,
            "open_price": 103.5,
            "vwap": 102.8,
            "prev_close": 100.0,
        },
        # 3. T+1 微亏 -1.5%：09:35 在 09:30~09:44 保护窗内观望，09:55 仍未触发硬止损
        "300001": {
            "code": "300001",
            "name": "正常波动股",
            "entry_price": 20.0,
            "entry_date": "2026-11-25",
            "shares": 300,
            "current_price": 19.70,
        },
    }

    # 早盘波动保护窗 09:35 不应误报高开/普通止损
    alerts_early = inspect_positions_for_exit_alerts(
        positions=positions,
        today_str=today,
        hhmm_int=935,
        ledger=ledger,
        now_ts=t0,
        write_spool=True,
    )
    assert alerts_early == []

    # 09:55 分流窗口：仅 600519 触发 P0 退出告警，且落入 spool
    alerts_split = inspect_positions_for_exit_alerts(
        positions=positions,
        today_str=today,
        hhmm_int=955,
        ledger=ledger,
        cooldown_sec=600.0,
        now_ts=t0 + 10.0,
        write_spool=True,
    )
    assert len(alerts_split) == 1
    al = alerts_split[0]
    assert al["code"] == "600519"
    assert al["action"] == "TAKE_PROFIT"
    assert al["priority"] == "P0_PROTECT"
    assert al["reason"] == "high_open_break_vwap_tp"
    assert "仅提示不自动下单" in al["message"]

    # Spool 归并后应出现在主卡顶部（P0_PROTECT）
    ing = ledger.ingest_spools()
    assert ing["inserted"] == 1
    dto = ledger.query_primary_stock_cards(trade_date=today)
    assert dto["cards"][0]["code"] == "600519"
    assert dto["cards"][0]["priority_tier"] == "P0_PROTECT"

    # 600s 冷却期内不重复刷屏，超过 600s 后允许再次提示
    assert inspect_positions_for_exit_alerts(
        positions=positions, today_str=today, hhmm_int=955, ledger=ledger, cooldown_sec=600.0, now_ts=t0 + 120.0
    ) == []
    assert len(inspect_positions_for_exit_alerts(
        positions=positions, today_str=today, hhmm_int=955, ledger=ledger, cooldown_sec=600.0, now_ts=t0 + 700.0
    )) == 1


def test_tk_bg_inspect_holding_exit_alerts_only_notifies_never_orders(tmp_path):
    from instock_MonitorTK import StockMonitorApp

    class _FakePos:
        code = "600001"
        name = "持仓测试"
        entry_price = 10.0
        entry_time = datetime(2026, 11, 25, 14, 30, 0)
        shares = 1000
        current_price = 9.50
        day_high = 10.0

        def to_dict(self):
            return {
                "code": self.code,
                "name": self.name,
                "entry_price": self.entry_price,
                "entry_time": self.entry_time.strftime("%H:%M:%S"),
                "shares": self.shares,
                "current_price": self.current_price,
                "day_high": self.day_high,
            }

    class _FakeGW:
        _positions = {"600001": _FakePos()}
        sell_called = False

        def sell(self, *args, **kwargs):
            self.sell_called = True
            raise AssertionError("巡检诊断绝不允许自动调用 sell() 下单！")

    class _FakeVoice:
        def __init__(self):
            self.spoken = []

        def announce(self, text, code=""):
            self.spoken.append((code, text))

    class _FakeLiveStrategy:
        def __init__(self):
            self.voice_announcer = _FakeVoice()

    app = object.__new__(StockMonitorApp)
    app.df_all = None
    popups = []
    app._safe_on_voice_alert = lambda c, n, m: popups.append((c, n, m))
    app.live_strategy = _FakeLiveStrategy()

    gw = _FakeGW()
    ledger = UnifiedSignalLedger(db_path=tmp_path / "tk_guard.db", spool_dir=tmp_path / "spool")
    alerts = app._bg_inspect_holding_exit_alerts(
        gw,
        price_map={"600001": 9.50},
        today_str="2026-11-26",
        hhmm_int=950,
        ledger=ledger,
        write_spool=True,
    )
    assert gw.sell_called is False
    assert len(alerts) == 1
    assert alerts[0]["action"] == "STOP_LOSS"
    assert len(popups) == 1 and popups[0][0] == "600001"
    assert len(app.live_strategy.voice_announcer.spoken) == 1
    assert app.live_strategy.voice_announcer.spoken[0][0] == "600001"


def test_backfill_events_from_signal_db_and_route_filter_fallback(tmp_path):
    import sqlite3
    ss_db = tmp_path / "signal_strategy.db"
    with sqlite3.connect(str(ss_db)) as conn:
        conn.execute(
            """
            CREATE TABLE signal_message (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT, code TEXT, name TEXT,
                signal_type TEXT, source TEXT, reason TEXT, score REAL
            )
            """
        )
        conn.executemany(
            "INSERT INTO signal_message (timestamp, code, name, signal_type, source, reason, score) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("2026-11-26 14:30:00", "600001", "龙头甲", "top_signal", "live_strategy", "顶部 risk", 90.0),
                ("2026-11-26 14:31:00", "000002", "普通乙", "ALERT", "live_strategy", "普通放量", 60.0),
                ("2026-11-24 09:31:00", "300003", "低开突破丙", "open_is_low", "live_strategy", "Open=Low强结构", 95.0),
            ],
        )
        conn.commit()

    ledger = UnifiedSignalLedger(db_path=tmp_path / "logs" / "signal_tracking" / "unified_ledger.db")
    bf1 = ledger.backfill_events_from_signal_db(ss_db, lookback_days=14)
    assert bf1["inserted"] == 3
    # 幂等去重，二次回填不再插入
    bf2 = ledger.backfill_events_from_signal_db(ss_db, lookback_days=14)
    assert bf2["inserted"] == 0

    assert ledger.query_available_dates() == ["2026-11-26", "2026-11-24"]

    # 1. 点击当日有命中的路径 live_strategy:top_signal
    dto_top = ledger.query_primary_stock_cards(route_filter="live_strategy:top_signal")
    assert dto_top["scope"] == "day"
    assert [c["code"] for c in dto_top["cards"]] == ["600001"]
    assert dto_top["cards"][0]["priority_tier"] == "P0_PROTECT"

    # 2. 点击当日未触发的历史红榜路径 live_strategy:open_is_low -> 自动回退最近14日显示历史个股
    dto_hist = ledger.query_primary_stock_cards(route_filter="live_strategy:open_is_low")
    assert dto_hist["scope"].startswith("recent_")
    assert [c["code"] for c in dto_hist["cards"]] == ["300003"]
    assert dto_hist["cards"][0]["priority_tier"] == "P1_ACTION"


def test_backfill_and_repair_prices_from_trading_signals_db(tmp_path):
    """验证从 trading_signals.db 四表精准匹配触发价，并自动更新已存在但 price=0 的历史/Spool 事件。"""
    import sqlite3
    import pytest

    ss_db = tmp_path / "signal_strategy.db"
    ts_db = tmp_path / "trading_signals.db"
    ledger_db = tmp_path / "logs" / "signal_tracking" / "unified_ledger.db"

    with sqlite3.connect(str(ss_db)) as conn:
        conn.execute(
            """
            CREATE TABLE signal_message (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT, code TEXT, name TEXT,
                signal_type TEXT, source TEXT, reason TEXT, score REAL
            )
            """
        )
        conn.executemany(
            "INSERT INTO signal_message (timestamp, code, name, signal_type, source, reason, score) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("2026-11-26 14:30:10", "600001", "多点分时甲", "top_signal", "live_strategy", "冲高回落", 85.0),
                ("2026-11-25 10:05:00", "000002", "历史信号乙", "open_is_low", "live_strategy", "开盘即最低", 92.0),
                ("2026-09-15 14:59:25", "002084", "海鸥住工", "bull_trap_exit", "live_strategy", "冲高回落 现价=5.21", 80.0),
                ("2026-11-26 09:35:00", "300003", "自选兜底丙", "low_open_breakout", "live_strategy", "低开高走", 88.0),
            ],
        )
        conn.commit()

    with sqlite3.connect(str(ts_db)) as conn:
        conn.execute("CREATE TABLE live_signal_history (timestamp TEXT, code TEXT, price REAL)")
        conn.execute("CREATE TABLE signal_history (date TEXT, code TEXT, price REAL)")
        conn.execute("CREATE TABLE selection_history (date TEXT, code TEXT, price REAL)")
        conn.execute("CREATE TABLE signal_performance_journal (timestamp TEXT, code TEXT, entry_price REAL)")
        conn.executemany(
            "INSERT INTO live_signal_history VALUES (?, ?, ?)",
            [
                ("2026-11-26 10:00:00", "600001", 11.11),
                ("2026-11-26 14:30:05", "600001", 12.34),  # 距离 14:30:10 最近
            ],
        )
        conn.execute("INSERT INTO signal_history VALUES (?, ?, ?)", ("2026-11-25", "000002", 23.45))
        conn.execute("INSERT INTO selection_history VALUES (?, ?, ?)", ("2026-11-26", "300003", 34.56))
        conn.execute("INSERT INTO signal_performance_journal VALUES (?, ?, ?)", ("2026-09-15 14:59:00", "002084", 5.19))
        conn.commit()

    # 先模拟旧版台账：已有 price=0.0 的历史事件与 Spool 事件
    ledger = UnifiedSignalLedger(db_path=ledger_db, spool_dir=tmp_path / "logs" / "signal_tracking" / "spool")
    with sqlite3.connect(str(ledger_db)) as conn:
        conn.executemany(
            """
            INSERT INTO events (event_id, trade_date, ts, source, code, name, route_id, signal_kind, priority_tier, price, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("sm:1", "2026-11-26", 0.0, "live_strategy", "600001", "多点分时甲", "live_strategy:top_signal", "top_signal", "P0_PROTECT", 0.0, "{}"),
                ("spool:old", "2026-09-15", 0.0, "live_strategy", "002084", "海鸥住工", "live_strategy:bull_trap_exit", "bull_trap_exit", "P0_PROTECT", 0.0, "{}"),
            ],
        )
        conn.commit()

    bf = ledger.backfill_events_from_signal_db(ss_db, lookback_days=2, trading_signals_db=ts_db)
    assert bf["inserted"] == 2  # sm:2(11-25), sm:4(11-26) 插入；sm:1 已存在但 price 被更新
    assert bf["updated"] >= 1

    # 旧日期如 2026-09-15 不在最近 2 日回填窗口内，切换历史日期时由 repair_missing_prices_from_trading_db 自动补全
    rep = ledger.repair_missing_prices_from_trading_db(trading_signals_db=ts_db, trade_date="2026-09-15")
    assert rep["updated"] >= 1

    # 同时验证无 trading_signals.db 记录时，可从 reason 中的 "现价=..." 兜底提取触发价
    with sqlite3.connect(str(ledger_db)) as conn:
        conn.execute(
            """
            INSERT INTO events (event_id, trade_date, ts, source, code, name, route_id, signal_kind, priority_tier, price, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("spool:regex", "2026-09-14", 0.0, "live_strategy", "600371", "万向德农", "live_strategy:bull_trap_exit", "bull_trap_exit", "P0_PROTECT", 0.0, '{"reason":"冲高回落 现价=13.95"}'),
        )
        conn.commit()
    rep_regex = ledger.repair_missing_prices_from_trading_db(trading_signals_db=ts_db, trade_date="2026-09-14")
    assert rep_regex["updated"] == 1

    cards_26 = {c["code"]: c for c in ledger.query_primary_stock_cards("2026-11-26")["cards"]}
    assert cards_26["600001"]["price"] == pytest.approx(12.34, rel=1e-4)
    assert cards_26["300003"]["price"] == pytest.approx(34.56, rel=1e-4)

    cards_25 = {c["code"]: c for c in ledger.query_primary_stock_cards("2026-11-25")["cards"]}
    assert cards_25["000002"]["price"] == pytest.approx(23.45, rel=1e-4)

    cards_0915 = {c["code"]: c for c in ledger.query_primary_stock_cards("2026-09-15")["cards"]}
    assert cards_0915["002084"]["price"] == pytest.approx(5.19, rel=1e-4)

    cards_0914 = {c["code"]: c for c in ledger.query_primary_stock_cards("2026-09-14")["cards"]}
    assert cards_0914["600371"]["price"] == pytest.approx(13.95, rel=1e-4)


def test_spool_append_and_ingest_auto_fill_prices(tmp_path):
    """验证实时 Spool 写入与归并入库均能全自动补全缺失触发价。"""
    import sqlite3
    import pytest
    ledger_db = tmp_path / "logs" / "signal_tracking" / "unified_ledger.db"
    spool_dir = tmp_path / "logs" / "signal_tracking" / "spool"
    ts_db = tmp_path / "trading_signals.db"
    with sqlite3.connect(str(ts_db)) as conn:
        conn.execute("CREATE TABLE signal_history (date TEXT, code TEXT, price REAL)")
        conn.execute("INSERT INTO signal_history VALUES (?, ?, ?)", ("2026-11-27", "600519", 1520.5))
        conn.commit()

    ledger = UnifiedSignalLedger(db_path=ledger_db, spool_dir=spool_dir)
    # 1) append_spool_event 从 detail.reason 自动提取显式价格
    assert ledger.append_spool_event("tk", {
        "event_id": "sp:reason",
        "trade_date": "2026-11-27",
        "ts": 1764201600.0,
        "source": "live_strategy",
        "code": "000001",
        "name": "平安银行",
        "route_id": "live_strategy:open_is_low",
        "signal_kind": "open_is_low",
        "priority_tier": "P1_ACTION",
        "price": 0.0,
        "detail": {"reason": "早盘强势 触发价=11.88"},
    })
    # 2) 无 reason 价格的 Spool 事件在 ingest_spools 归并入库时自动关联兄弟 trading_signals.db 补价
    assert ledger.append_spool_event("ats", {
        "event_id": "sp:db",
        "trade_date": "2026-11-27",
        "ts": 1764201610.0,
        "source": "hot_pool",
        "code": "600519",
        "name": "贵州茅台",
        "route_id": "hot_pool:LEADER_SWITCH",
        "signal_kind": "LEADER_SWITCH",
        "priority_tier": "P1_ACTION",
        "price": 0.0,
        "detail": {"reason": "龙头切换"},
    })

    stats = ledger.ingest_spools()
    assert stats["inserted"] == 2
    cards = {c["code"]: c for c in ledger.query_primary_stock_cards("2026-11-27")["cards"]}
    assert cards["000001"]["price"] == pytest.approx(11.88, rel=1e-4)
    assert cards["600519"]["price"] == pytest.approx(1520.5, rel=1e-4)


def test_classify_signal_tier_hot_pool_seats_are_p2_watch():
    for seat_kind in (
        "FIRST_OBSERVED_BOTTOM",
        "FIRST_OBSERVED_TREND",
        "PROMOTED_TO_TREND",
        "PROMOTED_TO_CORE_LEADER",
        "REARMED",
        "LEADER_SWITCH",
    ):
        tier, reason = classify_signal_tier(seat_kind)
        assert tier == "P2_WATCH", seat_kind
        assert reason == "resource_pool_observation"

    for action_kind in (
        "OPEN_LOW_VWAP_CONFIRMED",
        "HOLD_SUPPORT_CONFIRMED",
        "RECLAIM_CONFIRMED",
        "TIDE_VANGUARD_LAUNCH",
    ):
        tier, reason = classify_signal_tier(action_kind)
        assert tier == "P1_ACTION", action_kind
        assert reason == "empirical_redlist"


def test_evaluate_post_entry_exit_20cm_hard_stop_and_three_states():
    # 10cm 主板：-3.6% 立即触发硬止损；20cm 宽幅板：-4.2% 不触发，-5.1% 触发
    r_10 = evaluate_post_entry_exit_advice("000001", 10.0, 9.64, days_held=1, hhmm_int=935)
    assert r_10["action"] == "STOP_LOSS" and r_10["priority"] == "P0_PROTECT"
    assert r_10["hard_stop_threshold_pct"] == -3.5

    r_20_ok = evaluate_post_entry_exit_advice("300502", 100.0, 95.8, days_held=1, hhmm_int=935)
    assert r_20_ok["action"] == "HOLD" and r_20_ok["priority"] == "P2_WATCH"
    assert r_20_ok["hard_stop_threshold_pct"] == -5.0

    r_20_stop = evaluate_post_entry_exit_advice("688256", 100.0, 94.9, days_held=1, hhmm_int=935)
    assert r_20_stop["action"] == "STOP_LOSS" and r_20_stop["priority"] == "P0_PROTECT"
    assert r_20_stop["holding_state"] == "HARD_STOP"

    # 持仓走强（站稳昨高与日内 VWAP）
    r_strong = evaluate_post_entry_exit_advice(
        "002281", 78.30, 81.55, vwap=80.80, prev_high=81.03, days_held=1, hhmm_int=946
    )
    assert r_strong["action"] == "HOLD" and r_strong["holding_state"] == "HOLD_STRONG"

    # 板块转弱分歧但个股仍守承接与 VWAP：进入 HOLD_DIVERGENCE 观察，绝不发 P0 卖单
    r_div = evaluate_post_entry_exit_advice(
        "002281",
        78.30,
        85.29,
        vwap=82.26,
        support_anchor=81.03,
        sector_weakening=True,
        days_held=1,
        hhmm_int=1127,
    )
    assert r_div["action"] == "HOLD" and r_div["priority"] == "P2_WATCH"
    assert r_div["holding_state"] == "HOLD_DIVERGENCE"

    # 连续两根跌破承接位且反抽未收复 + 板块转弱：升级 P0 结构失效退出
    r_broken = evaluate_post_entry_exit_advice(
        "002281",
        78.30,
        80.60,
        vwap=81.50,
        support_anchor=81.03,
        below_support_bars=2,
        rebound_failed=True,
        sector_weakening=True,
        days_held=1,
        hhmm_int=1330,
    )
    assert r_broken["action"] == "TAKE_PROFIT" and r_broken["priority"] == "P0_PROTECT"
    assert r_broken["holding_state"] == "EXIT_STRUCTURE_BROKEN"


def test_price_resolver_rejects_future_live_signal_prices(tmp_path):
    import sqlite3
    import pytest

    ts_db = tmp_path / "trading_signals.db"
    with sqlite3.connect(str(ts_db)) as conn:
        conn.execute("CREATE TABLE live_signal_history (timestamp TEXT, code TEXT, price REAL)")
        conn.executemany(
            "INSERT INTO live_signal_history VALUES (?, ?, ?)",
            [
                ("2026-11-26 14:30:05", "600001", 12.34),
                ("2026-11-26 14:30:11", "600001", 13.99),  # 更近但发生在事件之后（未来价格）
                ("2026-11-26 14:35:00", "600002", 20.00),  # 仅存在未来价格
            ],
        )
        conn.commit()

    ledger = UnifiedSignalLedger(db_path=tmp_path / "unified_ledger.db", spool_dir=tmp_path / "spool")
    resolver = ledger._build_price_resolver(ts_db, min_day="2026-11-26", max_day="2026-11-26")

    assert resolver("2026-11-26", "600001", ts_str="2026-11-26 14:30:10") == pytest.approx(12.34, rel=1e-4)
    assert resolver("2026-11-26", "600002", ts_str="2026-11-26 14:30:10") == 0.0


def test_hot_pool_calibrated_config_suppresses_seat_transition_alerts(monkeypatch):
    from ats.fusion.hot_pool import HotPoolCalibratedConfig, HotPoolState, StockSeatState

    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: True)
    hp_state = HotPoolState(config=HotPoolCalibratedConfig())
    delivered = []
    hp_state.alert_callback = lambda c, n, r: (delivered.append((c, n, r)), True)[1]
    hp_state.current_trade_date = "2026-11-27"
    st = StockSeatState(code="002281", seat="TREND_WATCH", trade_date="2026-11-27", price=78.5)

    # 1. 纯席位变动在生产配置下静默降噪，不弹窗、不回调
    hp_state._emit_alert("PROMOTED_TO_CORE_LEADER", st, time.time(), "lead_race_breakout", 78.5)
    assert len(delivered) == 0
    assert hp_state.alerts_log[-1]["notification_suppressed"] == "seat_transition_p2_watch"
    assert hp_state.alerts_log[-1]["notification_delivered"] is False
    assert hp_state.alerts_log[-1]["priority_tier"] == "P2_WATCH"

    # 2. 真实形态确认 OPEN_LOW_VWAP_CONFIRMED 正常放行 P1_ACTION 回调
    hp_state._emit_alert("OPEN_LOW_VWAP_CONFIRMED", st, time.time(), "open_low_vwap_confirmed", 79.1)
    assert len(delivered) == 1
    assert hp_state.alerts_log[-1]["notification_delivered"] is True
    assert hp_state.alerts_log[-1]["priority_tier"] == "P1_ACTION"
