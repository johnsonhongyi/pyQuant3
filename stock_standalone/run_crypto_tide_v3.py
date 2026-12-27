# -*- coding: utf-8 -*-
"""
run_crypto_tide_v3.py
---------------------
独立启动器：数字货币潮汐钟摆 V3 24×7 全自动模拟交易与诊断系统。

用法：
  python run_crypto_tide_v3.py                # 启动独立 PyQt6 磁吸看板窗口 (24×7 后台运行)
  python run_crypto_tide_v3.py --headless     # 纯后台无界面 24×7 运行模式 (Ctrl+C 安全落盘)
  python run_crypto_tide_v3.py --replay       # 命令行快速多变体 V3 历史消融回放
  python run_crypto_tide_v3.py --days 3 --symbols BTCUSDT,ETHUSDT,SOLUSDT
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
from typing import List, Optional

from crypto_tide_v3.config import CryptoEngineConfig, load_crypto_config
from crypto_tide_v3.service import CryptoAutoEngineService


def _parse_symbols(raw: Optional[str]) -> Optional[List[str]]:
    if not raw:
        return None
    syms = [s.strip().upper() for s in raw.split(",") if s.strip()]
    return syms if syms else None


def run_headless(cfg: CryptoEngineConfig) -> int:
    svc = CryptoAutoEngineService(config=cfg, on_log=lambda line: print(line, flush=True))
    stop_flag = {"stop": False}

    def _handle_sig(_sig, _frame):
        stop_flag["stop"] = True

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    svc.start()
    last_hb = 0.0
    try:
        while not stop_flag["stop"]:
            now = time.time()
            if now - last_hb >= 60.0:
                last_hb = now
                snap = svc.get_ui_snapshot()
                d = snap["diagnostics"]
                fm = snap["frame_meta"]
                st = snap["storage"]
                print(
                    f"[心跳] {fm['wave_label']} | 水量{fm['mkt_water_vr']:.2f}x | "
                    f"净值${d['equity']:.2f} ({d['total_return_pct']:+.2f}%) | "
                    f"持仓{d['open_positions']} | 平仓{d['closed_trades']} 胜率{d['win_rate_pct']:.1f}% | "
                    f"Zstd {st['total_disk_kb']:.1f}KB",
                    flush=True,
                )
            time.sleep(1.0)
    finally:
        svc.stop(flush=True)
    return 0


def run_replay_cli(cfg: CryptoEngineConfig, days: int) -> int:
    svc = CryptoAutoEngineService(config=cfg, on_log=lambda line: print(line, flush=True))
    svc.load_persisted_state()
    rep = svc.run_replay_now(days=days)
    print(f"\n=== V3 多变体历史消融回放 (天数: {rep.get('days')}, 帧数: {rep.get('frames_processed')}, 耗时: {rep.get('elapsed_ms')}ms) ===")
    print(f"{'变体':<26} {'笔数':>5} {'胜率%':>7} {'PF':>6} {'净收益%':>9} {'均盈%':>8} {'最大回撤%':>9}")
    for row in rep.get("results") or []:
        print(
            f"{row['variant']:<26} {row['closed_trades']:>5} "
            f"{row['win_rate_pct']:>6.1f}% {row['profit_factor']:>6.2f} "
            f"{row['total_return_pct']:>+8.2f}% {row['avg_pnl_pct']:>+7.2f}% "
            f"{row['max_drawdown_pct']:>8.2f}%"
        )
    return 0


def run_gui(cfg: CryptoEngineConfig) -> int:
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.ui.main_dialog import CryptoTideV3Dialog

    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    svc = CryptoAutoEngineService(config=cfg)
    dlg = CryptoTideV3Dialog(service=svc, auto_start_service=True)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    rc = app.exec()
    dlg.shutdown_service()
    return int(rc)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="独立 24×7 数字货币潮汐钟摆 V3 全自动模拟交易系统")
    parser.add_argument("--headless", action="store_true", help="纯后台无界面 24×7 运行模式")
    parser.add_argument("--replay", action="store_true", help="命令行快速多变体历史回放")
    parser.add_argument("--days", type=int, default=3, help="回放天数 (默认 3)")
    parser.add_argument("--symbols", type=str, default="", help="逗号分隔币种列表，如 BTCUSDT,ETHUSDT")
    args = parser.parse_args(argv)

    cfg = load_crypto_config()
    custom_syms = _parse_symbols(args.symbols)
    if custom_syms:
        cfg = CryptoEngineConfig.from_dict({**cfg.to_dict(), "symbols": custom_syms})

    if args.replay:
        return run_replay_cli(cfg, days=max(1, args.days))
    if args.headless:
        return run_headless(cfg)
    return run_gui(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
