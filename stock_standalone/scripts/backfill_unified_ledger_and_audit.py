# -*- coding: utf-8 -*-
"""
scripts/backfill_unified_ledger_and_audit.py — 统一台账回填与生态/诱多杀跌只读体检 CLI

用法:
  只读冒烟审计（默认，绝不写入任何文件）:
      python scripts/backfill_unified_ledger_and_audit.py --root "D:\\JohnsonProgram\\instockMonitorTK" --minute-cache "G:\\minute_kline_cache.pkl" --dry-run

  显式回填归并历史 Spool 并结算 unified_ledger.db:
      python scripts/backfill_unified_ledger_and_audit.py --root "D:\\JohnsonProgram\\instockMonitorTK" --minute-cache "G:\\minute_kline_cache.pkl" --apply
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# 将工作区加入 sys.path 以便直接命令行调用
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_PKG = os.path.dirname(_SCRIPT_DIR)
if _ROOT_PKG not in sys.path:
    sys.path.insert(0, _ROOT_PKG)

from ats.holdings_sync_hub import evaluate_holdings_structure, sync_all_holdings
from ats.market_regime_and_trap_evaluator import MarketRegimeTrapEvaluator, load_minute_cache_daily_ohlc
from ats.today_buyable_selector import build_today_buyable_candidates
from ats.unified_signal_ledger import UnifiedSignalLedger


def main() -> int:
    parser = argparse.ArgumentParser(description="统一台账历史 Spool 回填与生态诱多杀跌体检")
    parser.add_argument("--root", type=str, default="", help="运行根目录（默认使用 sys_utils.get_app_root()）")
    parser.add_argument("--minute-cache", type=str, default="", help="分钟 K 线缓存路径（如 G:\\minute_kline_cache.pkl）")
    parser.add_argument("--lookback-days", type=int, default=10, help="信号回看交易日数（默认 10）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="只读审计模式（默认）")
    mode.add_argument("--apply", action="store_true", default=False, help="实际回填并结算 unified_ledger.db")
    args = parser.parse_args()

    if args.root:
        root_dir = Path(args.root)
    else:
        try:
            from sys_utils import get_app_root
            root_dir = Path(get_app_root())
        except Exception:
            root_dir = Path(_ROOT_PKG)

    mc_path = Path(args.minute_cache) if args.minute_cache else None
    print(f"=== 实盘生态与信号归集审计 ({'APPLY' if args.apply else 'DRY-RUN 只读'}) ===")
    print(f"根目录: {root_dir}")
    print(f"分钟缓存: {mc_path or 'auto'}")

    if args.apply:
        ledger_path = root_dir / "logs" / "signal_tracking" / "unified_ledger.db"
        ledger = UnifiedSignalLedger(db_path=ledger_path)
        ing = ledger.ingest_spools(max_files=200)
        print(f"[APPLY] Spool 归并结果: {ing}")
        st = ledger.settle_outcomes_from_minute_cache(
            minute_cache_path=mc_path,
            signal_strategy_db=root_dir / "signal_strategy.db",
            lookback_days=max(10, args.lookback_days),
        )
        print(f"[APPLY] 结算与记分卡更新: {st}")

    ev = MarketRegimeTrapEvaluator(
        root_dir=root_dir,
        minute_cache_path=mc_path,
        lookback_days=args.lookback_days,
    )
    reg = ev.refresh()
    r3 = reg["recent3_big_gain"]
    print(f"\n[生态灯] {reg['regime_label']} (state={reg['effective_state']}, raw_db={reg['raw_db_state']}, overridden={reg['state_overridden']})")
    print(f"  日期={reg['trade_date']} | 涨={reg['up_count']} 跌={reg['down_count']} | 温度={reg['temperature']} | 连跌={reg['consecutive_down_days']}日")
    print(f"  近3日大涨次日: 样本={r3['sample_count']} | 低开率={r3['gap_down_rate']*100:.1f}% | 杀跌<-3%={r3['kill3_rate']*100:.1f}% | T1开均={r3['avg_t1_open']:+.2f}% | T1收均={r3['avg_t1_close']:+.2f}%")
    print(f"  指引: {reg['action_guidance']}")

    print(f"\n[近{args.lookback_days}日全系统信号体检 Top 15]")
    print(f"  {'RouteID':32s} | {'N':4s} | {'低开%':6s} | {'杀跌%':6s} | {'诱多%':6s} | {'收红%':6s} | {'T1收均':7s} | 门禁")
    for r in reg["route_stats"][:15]:
        print(
            f"  {r['route_id'][:32]:32s} | {r['sample_count']:4d} | {r['gap_down_rate']*100:5.1f}% | "
            f"{r['kill3_rate']*100:5.1f}% | {r['bull_trap_rate']*100:5.1f}% | {r['win_rate']*100:5.1f}% | "
            f"{r['avg_t1_close']:+6.2f}% | {r['auto_gate']}"
        )

    _, minute_ohlc = load_minute_cache_daily_ohlc(mc_path)
    holdings = sync_all_holdings(root_dir=root_dir)
    h_eval = evaluate_holdings_structure(holdings, minute_day_ohlc=minute_ohlc)
    print(f"\n[当前多源持仓结构 ({len(h_eval)} 只)]")
    for h in h_eval[:15]:
        print(
            f"  {h['code']} {h['name'][:6]:6s} | {h['source_label']:4s} | 成本:{h['cost_price']:7.2f} 现:{h['current_price']:7.2f} | "
            f"浮盈:{h['pnl_pct']:+6.2f}% | {h['status_label']} | {h['action_hint'][:28]}"
        )

    buyable = build_today_buyable_candidates(
        regime_snapshot=reg,
        root_dir=root_dir,
        only_allowed=True,
        only_buyable=True,
    )
    print(f"\n[今日可买精选] 原始={buyable['total_raw']} | 放行可买={buyable['allowed_count']} | 拦截={buyable['blocked_count']}")
    if buyable["empty_reason"]:
        print(f"  提示: {buyable['empty_reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
