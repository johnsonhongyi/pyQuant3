# -*- coding: utf-8 -*-
"""
scripts/eval_tide_pendulum_backtest.py
--------------------------------------
全市场多日滚动「潮汐 + 日线定位总闸门 + 钟摆逃逸 VWAP」因果回测 CLI 入口。

示例：
    python scripts/eval_tide_pendulum_backtest.py
    python scripts/eval_tide_pendulum_backtest.py --days 2026-12-21,2026-12-22,2026-12-23,2026-12-24,2026-12-25
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_SCRIPT_ROOT = Path(__file__).resolve().parents[1]
if str(_SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_ROOT))

from ats.fusion.daily_position_matrix import DailyHistoryCube
from ats.fusion.replay import load_minute_cache
from ats.fusion.tide_pendulum_backtest import RollingMultiDayBacktester, discover_cache_days


def _print_table(title: str, tbl: dict) -> None:
    print(f"\n=== {title} ===")
    print(f"{'分组':38s} {'样本':>5s} {'胜率%':>6s} {'盈亏比':>6s} {'均盈%':>8s} {'T1开%':>7s} {'T1高%':>7s} {'T1>=3%':>7s} {'涨停%':>6s}")
    for k, v in tbl.items():
        print(
            f"{str(k)[:38]:38s} {v['count']:5d} {v['win_rate_pct']:6.1f} {v['profit_factor']:6.2f} "
            f"{v['avg_net_pnl_pct']:+8.3f} {v['avg_t1_open_pct']:+7.2f} {v['avg_t1_high_pct']:+7.2f} "
            f"{v['t1_hit_3pct_rate']:7.1f} {v['t1_limit_up_rate']:6.1f}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="全市场多日滚动潮汐+钟摆逃逸回测评估")
    parser.add_argument("--pkl", default=r"G:\minute_kline_cache.pkl", help="分钟缓存 pkl 路径")
    parser.add_argument("--daily-h5", default="", help="可选日线 HDF5 路径（默认自动解析 RAMDisk tdx_all_df_300.h5）")
    parser.add_argument("--days", default="", help="逗号分隔的交易日列表（默认自动发现完整连续交易日）")
    parser.add_argument("--friction-pct", type=float, default=0.15, help="双边交易摩擦成本 %%")
    parser.add_argument("--hold-days", type=int, default=3, help="最大持有交易日数")
    parser.add_argument("--slot-step", type=int, default=1, help="分钟采样步长")
    parser.add_argument("--out-dir", default="", help="报告输出目录")
    parser.add_argument("--no-export", action="store_true", help="不落盘报告")
    parser.add_argument("--ablation", action="store_true", default=True, help="运行 8 组策略消融对比（默认开启）")
    parser.add_argument("--single", action="store_true", help="仅运行单模式基线回测")
    parser.add_argument("--diagnose", default="", help="逗号分隔的目标股代码（如 002645,002235,002415），输出全链路取证审计报告")
    args = parser.parse_args()

    t0 = time.perf_counter()
    print(f"[1/3] 加载分钟缓存: {args.pkl}")
    cache = load_minute_cache(args.pkl)
    days = [d.strip() for d in args.days.split(",") if d.strip()] if args.days else discover_cache_days(cache)
    print(f"      发现完整交易日 ({len(days)}): {days} ({time.perf_counter() - t0:.2f}s)")

    t1 = time.perf_counter()
    print("[2/3] 加载全市场日线立方体...")
    cube = DailyHistoryCube.from_hdf5(args.daily_h5 or None, max_days=80)
    synth = cube.append_or_synthesize_from_minute_cache(cache, target_days=None)
    print(f"      源={cube.source} 股票={len(cube.codes)} 日期={cube.dates[0]}..{cube.dates[-1]} (分钟补合成={synth}) ({time.perf_counter() - t1:.2f}s)")

    bt = RollingMultiDayBacktester()
    if args.single:
        print("[3/3] 执行全市场多日滚动因果回测（单模式基线）...")
        res = bt.run(
            cache,
            cube,
            days=days,
            friction_pct=args.friction_pct,
            hold_max_days=args.hold_days,
            slot_step=args.slot_step,
            progress_cb=lambda msg: print(f"      {msg}"),
        )

        ov = res["overall"]
        print("\n================ 总体回测结果 ================")
        print(
            f"信号日: {res['signal_days']} | 总笔数: {ov['count']} (日均 {ov['avg_per_day']}) | "
            f"胜率: {ov['win_rate_pct']:.1f}% | 盈亏比(PF): {ov['profit_factor']:.2f} | "
            f"扣费均盈: {ov['avg_net_pnl_pct']:+.3f}% | 均赢: {ov['avg_win_pct']:+.2f}% | 均亏: {ov['avg_loss_pct']:+.2f}%"
        )
        print(
            f"T+1开盘均: {ov['avg_t1_open_pct']:+.2f}% | T+1最高均: {ov['avg_t1_high_pct']:+.2f}% | "
            f">=3%: {ov['t1_hit_3pct_rate']:.1f}% | >=5%: {ov['t1_hit_5pct_rate']:.1f}% | 涨停: {ov['t1_limit_up_rate']:.1f}% | "
            f"单帧逃逸 avg/p95: {ov['avg_frame_escape_ms']:.3f}ms / {ov['p95_frame_escape_ms']:.3f}ms"
        )
        _print_table("1. 按逃逸原型", res["by_escape_type"])
        _print_table("2. 按潮汐板块强度", res["by_sector_fs"])
        _print_table("3. 按触发时段", res["by_time_bucket"])
        _print_table("4. 按信号交易日稳定性", res["by_day"])
        _print_table("5. 三维交叉组合 Top (样本>=5)", dict(list(res["by_combo"].items())[:12]))

        if res["notable_cases"]:
            print("\n=== 重点关注标杆股 ===")
            for t in res["notable_cases"]:
                print(
                    f"  {t['signal_date']} {t['entry_hhmm']} {t['code']} {t['name']} {t['escape_type']} "
                    f"({t['score']:.0f}分) 板块={t['sector_name']}(fs={t['sector_fs']:.0f}) "
                    f"T1高={t['t1_high_pct']:+.2f}% 扣费净盈={t['net_wave_pnl_pct']:+.2f}% 退出={t['exit_rule']}"
                )

        if not args.no_export:
            md_p, json_p = bt.export_report(res, out_dir=args.out_dir or None)
            print(f"\n报告已导出:\n  MD  : {md_p}\n  JSON: {json_p}")
        return 0

    print("[3/3] 执行全市场多日滚动 7 组策略消融对比...")
    ab = bt.run_ablation_suite(
        cache,
        cube,
        days=days,
        friction_pct=args.friction_pct,
        hold_max_days=args.hold_days,
        slot_step=args.slot_step,
        progress_cb=lambda msg: print(f"      {msg}"),
    )
    print("\n================ 每日全市场涨跌宽度（锚点补齐验证） ================")
    for ds, bd in ab["breadth_by_day"].items():
        print(f"  {ds}: 上涨占比={bd['up_ratio_pct']:4.1f}%  均涨跌={bd['avg_dp_pct']:+5.2f}%  中位数={bd['med_dp_pct']:+5.2f}%")

    print(
        f"\n================ 8 组策略消融并排对比 (分时方向单帧 avg/p95: "
        f"{ab['avg_frame_regime_ms']:.3f}ms / {ab['p95_frame_regime_ms']:.3f}ms | "
        f"V3水量赛马动能 avg/p95: {ab.get('avg_v3_frame_ms', 0):.3f}ms / {ab.get('p95_v3_frame_ms', 0):.3f}ms | "
        f"总耗时 {ab['total_elapsed_sec']:.2f}s) ================"
    )
    print(f"{'方案':22s} {'样本':>5s} {'日均':>5s} {'胜率%':>6s} {'盈亏比':>6s} {'均盈%':>8s} {'超额%':>8s} {'均赢%':>7s} {'均亏%':>7s} {'T1开%':>7s} {'T1高%':>7s} {'涨停%':>6s}")
    for label, v in ab["summary_table"].items():
        star = "*" if label == ab["best_label"] else " "
        print(
            f"{star}{label:21s} {v['count']:5d} {v['avg_per_day']:5.1f} {v['win_rate_pct']:6.1f} "
            f"{v['profit_factor']:6.2f} {v['avg_net_pnl_pct']:+8.3f} {v.get('alpha_vs_mkt_pct', 0.0):+8.3f} "
            f"{v['avg_win_pct']:+7.2f} {v['avg_loss_pct']:+7.2f} "
            f"{v['avg_t1_open_pct']:+7.2f} {v['avg_t1_high_pct']:+7.2f} {v['t1_limit_up_rate']:6.1f}"
        )

    best_label = ab["best_label"]
    best_res = ab["variants"][best_label]
    print(f"\n>>> 最优方案: {best_label} <<<")
    p_stats = best_res.get("pool_stats_by_day") or (ab["variants"].get("V3_POOL_SURGE_LOCK") or {}).get("pool_stats_by_day") or {}
    if p_stats:
        print("\n=== 异动观察池日终规模 ===")
        for ds, st in p_stats.items():
            print(f"  {ds}: added={st['added']:3d} kept={st['kept']:3d} evicted={st['evicted']:3d} total={st['total']:3d}")
    _print_table(f"{best_label} 按日稳定性", best_res["by_day"])
    _print_table(f"{best_label} 按逃逸原型", best_res["by_escape_type"])
    _print_table(f"{best_label} 按潮汐板块强度", best_res["by_sector_fs"])
    if best_res["notable_cases"]:
        print(f"\n=== {best_label} 重点标杆股 ===")
        for t in best_res["notable_cases"]:
            print(
                f"  {t['signal_date']} {t['entry_hhmm']} {t['code']} {t['name']} {t['escape_type']} "
                f"({t['score']:.0f}分) 板块={t['sector_name']}(fs={t['sector_fs']:.0f}) "
                f"T1高={t['t1_high_pct']:+.2f}% 扣费净盈={t['net_wave_pnl_pct']:+.2f}% 退出={t['exit_rule']}"
            )

    if not args.no_export:
        md_p, json_p = bt.export_ablation_report(ab, out_dir=args.out_dir or None)
        print(f"\n消融报告已导出:\n  MD  : {md_p}\n  JSON: {json_p}")

    if args.diagnose:
        diag_codes = [c.strip() for c in args.diagnose.split(",") if c.strip()]
        if diag_codes:
            print(f"\n[取证] 生成全链路因果取证审计报告: {diag_codes} ...")
            diag_res = bt.diagnose_stock_timeline(
                cache, cube, diag_codes, days=days,
                snaps_bundle=ab.get("_snaps_bundle"),
                out_dir=args.out_dir or None,
            )
            for c6, info in diag_res.items():
                print(f"  {c6} {info['name']}: days={info['days']} alerts={info['live_alerts']} -> {info['md_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
