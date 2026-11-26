# -*- coding: utf-8 -*-
"""tests/test_resonance_funnel.py — 盘前80股潜伏池 + 09:25竞价狙击 + 14:30尾盘潜伏共振漏斗单元测试"""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ats.resonance_funnel import (
    CorePoolItem,
    ResonanceFunnelController,
    build_premarket_core_pool,
    check_funnel_hard_veto,
    check_regime_gate,
    evaluate_auction_sniper_candidates,
    evaluate_tail_lurking_candidates,
    fetch_instock_9988_candidates,
    load_hot_pool_seats_from_dir,
)
from ats.unified_signal_ledger import classify_signal_tier


def test_build_premarket_core_pool_fusion_filters_and_cap():
    hot_seats = {
        "600001": {
            "seat": "CORE_LEADER",
            "name": "龙头甲",
            "watch_score": 88.0,
            "primary_sector": "半导体",
            "evidence": {
                "open_low_vwap_confirmed": True,
                "selection_evidence": {"liquidity_amount_yuan": 5.0e8},
            },
        },
        "000002": {
            "seat": "TREND_WATCH",
            "name": "ST风险股",
            "watch_score": 90.0,
            "evidence": {"selection_evidence": {"liquidity_amount_yuan": 3.0e8}},
        },
        "000003": {
            "seat": "BOTTOM_WATCH",
            "name": "微盘低流",
            "watch_score": 85.0,
            "evidence": {"selection_evidence": {"liquidity_amount_yuan": 3.0e7}},
        },
    }
    instock_map = {
        "600001": {
            "code": "600001",
            "name": "龙头甲",
            "tables": ["keep_increasing", "enter"],
            "amount_yuan": 4.2e8,
        },
        "300010": {
            "code": "300010",
            "name": "过热飙股",
            "tables": ["enter"],
            "pct_5d": 42.0,
            "amount_yuan": 3.0e8,
        },
    }
    for i in range(10, 110):
        instock_map[f"601{i:03d}"] = {
            "code": f"601{i:03d}",
            "name": f"标的{i}",
            "tables": ["keep_increasing"],
            "amount_yuan": 2.5e8,
        }

    selector_df = pd.DataFrame([
        {"code": "600001.SH", "name": "龙头甲", "score": 92.0, "amount": 5.0e8},
        {"code": "002001", "name": "潜伏乙", "score": 80.0, "amount": 2.2e8},
    ])

    pool = build_premarket_core_pool(
        hot_pool_seats=hot_seats,
        instock_map=instock_map,
        selector_df=selector_df,
        trade_date="2026-11-26",
        max_size=80,
        min_amount_yuan=1.5e8,
    )

    assert len(pool) == 80
    assert "000002" not in pool  # ST 被过滤
    assert "000003" not in pool  # 低流动性被过滤
    assert "300010" not in pool  # 5日过热 >30% 被过滤
    assert "600001" in pool
    leader = pool["600001"]
    assert set(leader.sources) == {"hotpool", "instock", "selector"}
    assert "hotpool:core_leader" in leader.confluence_tags
    assert "hotpool:open_low" in leader.confluence_tags
    assert "instock:keep_increasing" in leader.confluence_tags
    assert "selector:top" in leader.confluence_tags
    assert leader.base_score > pool["002001"].base_score


def test_fetch_instock_9988_offline_fallback_and_hot_pool_dir(tmp_path):
    cache_file = tmp_path / "premarket_instock_cache_2026-11-26.json"
    cache_file.write_text(json.dumps({"600519": {"code": "600519", "name": "示例", "tables": ["enter"]}}), encoding="utf-8")

    # pytest 下安全读取同日缓存，不发真实外网
    got = fetch_instock_9988_candidates(trade_date="2026-11-26", cache_dir=tmp_path)
    assert "600519" in got

    got_missing = fetch_instock_9988_candidates(trade_date="2026-11-27", cache_dir=tmp_path)
    assert got_missing == {}

    # hot_pool manifest + gzip ui 读取
    hp_dir = tmp_path / "fusion_shadow"
    hp_dir.mkdir(parents=True)
    ui_gz = hp_dir / "hot_pool_2026-11-26.ui.0.json.gz"
    with gzip.open(ui_gz, "wt", encoding="utf-8") as f:
        json.dump({"seats": {"600941": {"seat": "TREND_WATCH", "watch_score": 88.0}}}, f)
    manifest = hp_dir / "hot_pool_2026-11-26.json"
    manifest.write_text(json.dumps({"ui": ui_gz.name}), encoding="utf-8")

    seats = load_hot_pool_seats_from_dir(hp_dir)
    assert "600941" in seats


def test_regime_gate_and_hard_veto():
    assert check_regime_gate({"stage": "WARMING"}, is_core_leader=False)[0] is True
    assert check_regime_gate({"stage": "COOLING_EBB"}, is_core_leader=False) == (False, "regime_ebb_block_non_leader")
    assert check_regime_gate({"stage": "COOLING_EBB"}, is_core_leader=True)[0] is True
    assert check_regime_gate({"stage": "OVERHEATED"}, is_core_leader=False) == (False, "regime_overheat_block_chase")
    assert check_regime_gate({"stage": "ICE_COLD"}, is_core_leader=False, open_low_confirmed=False)[0] is False
    assert check_regime_gate({"stage": "ICE_COLD"}, is_core_leader=False, open_low_confirmed=True)[0] is True

    assert check_funnel_hard_veto("600001", pct=9.9, price=11.0)[0] is True
    assert check_funnel_hard_veto("300001", pct=19.8, price=22.0)[0] is True
    assert check_funnel_hard_veto("600001", pct=7.2, price=11.0, vwap=10.2)[0] is True  # >3% above vwap & >6.5%
    assert check_funnel_hard_veto("600001", pct=-2.5, price=9.8)[0] is True
    assert check_funnel_hard_veto(
        "600001", pct=2.5, price=10.5, vwap=10.4, last_veto_by_code={"600001": (1000.0, "水下诱多")}, now_ts=1050.0
    )[0] is True
    assert check_funnel_hard_veto(
        "600001", pct=2.5, price=10.5, vwap=10.4, last_veto_by_code={"600001": (1000.0, "水下诱多")}, now_ts=1200.0
    )[0] is False


def test_evaluate_auction_sniper_and_tail_lurking():
    pool = {
        "600001": CorePoolItem(
            code="600001",
            name="核心龙",
            sources=["hotpool", "instock"],
            confluence_tags=["hotpool:core_leader", "instock:enter"],
            base_score=130.0,
            seat="CORE_LEADER",
            open_low_confirmed=True,
            sector="算力",
        ),
        "000002": CorePoolItem(
            code="000002",
            name="跟风股",
            sources=["instock"],
            confluence_tags=["instock:keep_increasing"],
            base_score=70.0,
            seat="TREND_WATCH",
            open_low_confirmed=False,
            sector="地产",
        ),
        "000003": CorePoolItem(
            code="000003",
            name="核按钮股",
            sources=["instock"],
            confluence_tags=["instock:enter"],
            base_score=90.0,
            seat="TREND_WATCH",
            sector="其他",
        ),
    }

    df_snap = pd.DataFrame(
        [
            {"name": "核心龙", "trade": 10.30, "open": 10.30, "low": 10.29, "high": 10.35, "percent": 3.0, "vwap": 10.20, "volume": 50000},
            {"name": "跟风股", "trade": 10.20, "open": 10.20, "low": 10.05, "high": 10.25, "percent": 2.0, "vwap": 10.10, "volume": 20000},
            {"name": "核按钮股", "trade": 9.60, "open": 9.60, "low": 9.50, "high": 9.70, "percent": -4.0, "vwap": 9.75, "volume": 30000},
            {"name": "非核心股", "trade": 12.30, "open": 12.30, "low": 12.30, "high": 12.35, "percent": 3.2, "vwap": 12.10, "volume": 80000},
        ],
        index=["600001.SH", "000002", "000003", "600999"],
    )
    cross_map = {
        "600001": {"is_leader": True, "sector": "算力", "sector_resonance": 88.0},
        "000002": {"is_leader": False, "sector": "地产", "sector_resonance": 40.0},
    }

    # 1. WARMING 下两只合格，600001 排第一，非核心池 600999 不进入
    auct = evaluate_auction_sniper_candidates(
        df_snap, pool, cross_map=cross_map, regime={"stage": "WARMING"}, top_k=5
    )
    assert [c.code for c in auct] == ["600001", "000002"]
    assert auct[0].route_id == "funnel:auction_sniper"
    assert auct[0].priority_tier == "P1_ACTION"
    assert "Open≈Low强结构" in auct[0].reason

    # 2. COOLING_EBB 仅放行核心龙头 600001
    auct_ebb = evaluate_auction_sniper_candidates(
        df_snap, pool, cross_map=cross_map, regime={"stage": "COOLING_EBB"}, top_k=5
    )
    assert [c.code for c in auct_ebb] == ["600001"]

    # 3. 尾盘潜伏：增加一只破 VWAP 的股与一只长上影回落股
    pool["000004"] = CorePoolItem(code="000004", name="破均线", sources=["selector"], base_score=95.0)
    pool["000005"] = CorePoolItem(code="000005", name="长上影", sources=["selector"], base_score=95.0)
    df_tail = pd.DataFrame(
        [
            {"name": "核心龙", "trade": 10.30, "open": 10.10, "low": 10.09, "high": 10.35, "percent": 3.0, "vwap": 10.18},
            {"name": "破均线", "trade": 10.10, "open": 10.15, "low": 10.05, "high": 10.30, "percent": 1.0, "vwap": 10.25},
            {"name": "长上影", "trade": 10.20, "open": 10.10, "low": 10.05, "high": 10.75, "percent": 2.0, "vwap": 10.12},
        ],
        index=["600001", "000004", "000005"],
    )
    tail = evaluate_tail_lurking_candidates(
        df_tail, pool, cross_map=cross_map, regime={"stage": "WARMING"}, top_k=5
    )
    assert [c.code for c in tail] == ["600001"]
    assert tail[0].route_id == "funnel:tail_lurking"
    assert "站稳均线" in tail[0].reason


def test_controller_windows_budget_dedup_and_redlist():
    ctrl = ResonanceFunnelController(max_daily_p1=2, top_k_per_window=5, enable_instock_http=False)
    hot_seats = {
        "600001": {"seat": "CORE_LEADER", "name": "龙头A", "watch_score": 90.0, "evidence": {"open_low_vwap_confirmed": True}},
        "600002": {"seat": "TREND_WATCH", "name": "趋势B", "watch_score": 85.0},
        "600003": {"seat": "TREND_WATCH", "name": "趋势C", "watch_score": 82.0},
    }
    df_snap = pd.DataFrame(
        [
            {"name": "龙头A", "trade": 10.30, "open": 10.30, "low": 10.29, "high": 10.35, "percent": 3.0, "vwap": 10.20, "volume": 10000},
            {"name": "趋势B", "trade": 10.25, "open": 10.20, "low": 10.18, "high": 10.30, "percent": 2.5, "vwap": 10.15, "volume": 10000},
            {"name": "趋势C", "trade": 10.20, "open": 10.15, "low": 10.10, "high": 10.25, "percent": 2.0, "vwap": 10.10, "volume": 10000},
        ],
        index=["600001", "600002", "600003"],
    )

    # 盘中非黄金时间不触发
    assert ctrl.step(df_snap, hot_pool_seats=hot_seats, hhmm_override=1030, trade_date="2026-11-26") == []

    # 09:20 仅构建核心池，不发射
    assert ctrl.step(df_snap, hot_pool_seats=hot_seats, hhmm_override=920, trade_date="2026-11-26") == []
    assert len(ctrl.get_core_pool()) == 3

    # 09:26 触发竞价狙击，受 max_daily_p1=2 限制只放出 2 只
    got_auct = ctrl.step(df_snap, hot_pool_seats=hot_seats, hhmm_override=926, trade_date="2026-11-26")
    assert len(got_auct) == 2

    # 同一天 14:35 已达预算上限不再发放
    assert ctrl.step(df_snap, hot_pool_seats=hot_seats, hhmm_override=1435, trade_date="2026-11-26") == []

    # 跨日自动重置，且 14:35 进入 TAIL_LURKING
    got_next = ctrl.step(df_snap, hot_pool_seats=hot_seats, hhmm_override=1435, trade_date="2026-11-27")
    assert len(got_next) == 2
    assert all(c.window == "TAIL_LURKING" for c in got_next)
    # 同日同窗二次步进不会重复播报
    assert ctrl.step(df_snap, hot_pool_seats=hot_seats, hhmm_override=1440, trade_date="2026-11-27") == []

    assert classify_signal_tier("AUCTION_SNIPER") == ("P1_ACTION", "empirical_redlist")
    assert classify_signal_tier("TAIL_LURKING") == ("P1_ACTION", "empirical_redlist")


def test_stock_live_strategy_bypass_hook_submission():
    from stock_live_strategy import StockLiveStrategy

    class _DummyExec:
        def __init__(self):
            self.submitted = []

        def submit(self, fn, ctx):
            self.submitted.append((fn, ctx))

    class _DummyHotPool:
        seats = {"600001": {"seat": "CORE_LEADER", "name": "核心龙", "watch_score": 90.0}}

    class _DummyShadow:
        _hot_pool = _DummyHotPool()
        last_veto_by_code = {}

        def current_regime(self, now=None):
            return {"stage": "WARMING"}

    strat = object.__new__(StockLiveStrategy)
    strat._io_executor = _DummyExec()
    strat._is_stopping = False
    strat.trading_logger = None

    df_snap = pd.DataFrame(
        [{"name": "核心龙", "trade": 10.30, "open": 10.30, "low": 10.29, "high": 10.35, "percent": 3.0, "vwap": 10.20, "volume": 10000}],
        index=["600001"],
    )

    # 使用可控时间覆盖：固定为 09:26 本地时间戳测试控制器与 _submit_resonance_alert
    ctrl = ResonanceFunnelController(enable_instock_http=False)
    strat._resonance_funnel = ctrl
    cands = ctrl.step(
        df_snap=df_snap,
        cross_map={"600001": {"is_leader": True, "sector": "算力", "sector_resonance": 85.0}},
        regime=_DummyShadow().current_regime(),
        hot_pool_seats=_DummyHotPool.seats,
        hhmm_override=926,
        trade_date="2026-11-26",
    )
    assert len(cands) == 1
    strat._submit_resonance_alert(cands[0], now_ts=1764120360.0)
    assert len(strat._io_executor.submitted) == 1
    _fn, ctx = strat._io_executor.submitted[0]
    assert ctx["sig_type_override"] == "AUCTION_SNIPER"
    assert ctx["action"] == "买入"
    assert ctx["code"] == "600001"
