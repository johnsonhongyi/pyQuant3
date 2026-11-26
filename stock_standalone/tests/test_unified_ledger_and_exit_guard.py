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
