# -*- coding: utf-8 -*-
"""
tools/db_hygiene_and_settlement.py
===================================
TK / ATS 数据黑洞治理、历史重复清理、T+1/T+3 自动结算与账务体检一站式维护工具。

用法示例:
  python tools/db_hygiene_and_settlement.py --root "D:\\JohnsonProgram\\instockMonitorTK" --dry-run
  python tools/db_hygiene_and_settlement.py --root "D:\\JohnsonProgram\\instockMonitorTK" --apply --vacuum
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

if not getattr(sys, "frozen", False) and "__compiled__" not in globals():
    _ROOT_REPO = str(Path(__file__).resolve().parent.parent)
    if _ROOT_REPO not in sys.path:
        sys.path.insert(0, _ROOT_REPO)


def _backup_sqlite_safe(src_db: Path, backup_dir: Path) -> Optional[Path]:
    """使用 sqlite3.Connection.backup 创建一致性只读热备副本。"""
    if not src_db.is_file():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    dst = backup_dir / src_db.name
    with sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0) as src:
        with sqlite3.connect(str(dst)) as out:
            src.backup(out)
    return dst


def _audit_paper_account_readonly(root: Path) -> Dict[str, Any]:
    pa = root / "logs" / "paper_account_state.json"
    if not pa.is_file():
        return {"present": False}
    try:
        data = json.loads(pa.read_text(encoding="utf-8"))
        orders = data.get("orders") or []
        if isinstance(orders, dict):
            orders = list(orders.values())
        actions = Counter(o.get("action") for o in orders)
        lots: Dict[str, List[List[Any]]] = defaultdict(list)
        closed = []
        unmatched_sell = 0
        morning_930_sells = 0
        for o in orders:
            code = str(o.get("code") or "")
            act = str(o.get("action") or "").upper()
            px = float(o.get("price") or 0.0)
            vol = float(o.get("volume") or 0.0)
            ts = str(o.get("timestamp") or "")
            if act in ("SELL", "EXIT", "REDUCE") and "T09:30:" in ts:
                morning_930_sells += 1
            if px <= 0 or vol <= 0:
                continue
            if act in ("BUY", "ADD"):
                lots[code].append([px, vol])
            elif act in ("SELL", "EXIT", "REDUCE"):
                rem = vol
                while rem > 0 and lots[code]:
                    bpx, bvol = lots[code][0]
                    m = min(rem, bvol)
                    closed.append(((px / bpx - 1.0) * 100.0, (px - bpx) * m))
                    rem -= m
                    lots[code][0][1] -= m
                    if lots[code][0][1] <= 1e-6:
                        lots[code].pop(0)
                if rem > 1e-6:
                    unmatched_sell += 1
        wins = [r for r, _ in closed if r > 0.15]
        return {
            "present": True,
            "trade_date": data.get("trade_date"),
            "reported_equity": (data.get("account") or {}).get("total_equity"),
            "total_orders": len(orders),
            "actions": dict(actions),
            "fifo_matched_trades": len(closed),
            "fifo_win_rate_pct": round(len(wins) / len(closed) * 100.0, 2) if closed else None,
            "fifo_avg_return_pct": round(sum(r for r, _ in closed) / len(closed), 2) if closed else None,
            "fifo_total_pnl": round(sum(p for _, p in closed), 2) if closed else 0.0,
            "unmatched_sell_orders": unmatched_sell,
            "morning_0930_sells": morning_930_sells,
        }
    except Exception as exc:
        return {"present": True, "error": str(exc)}


def _fix_signal_message_timestamps(ss_db: Path, dry_run: bool) -> Dict[str, Any]:
    if not ss_db.is_file():
        return {"present": False}
    mode = f"file:{ss_db}?mode=ro" if dry_run else str(ss_db)
    uri = dry_run
    with sqlite3.connect(mode, uri=uri, timeout=5.0) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(signal_message)").fetchall()}
        if "created_date" in cols:
            cnt = int(conn.execute(
                "SELECT COUNT(*) FROM signal_message WHERE length(timestamp) <= 8 AND created_date IS NOT NULL AND length(created_date) >= 10"
            ).fetchone()[0])
            if not dry_run and cnt > 0:
                conn.execute(
                    "UPDATE signal_message SET timestamp = created_date || ' ' || timestamp WHERE length(timestamp) <= 8 AND created_date IS NOT NULL AND length(created_date) >= 10"
                )
                conn.commit()
            return {"present": True, "dirty_short_timestamps": cnt, "fixed": 0 if dry_run else cnt}
        return {"present": True, "dirty_short_timestamps": 0, "fixed": 0}


def run_hygiene_and_settlement(
    root_dir: str,
    *,
    apply: bool = False,
    vacuum: bool = False,
    keep_days: int = 60,
    skip_iterations: bool = False,
    keep_linkage_backups: int = 3,
    force_resettel: bool = False,
    with_scorecard: bool = False,
) -> Dict[str, Any]:
    root = Path(root_dir).resolve()
    ts_db = root / "trading_signals.db"
    ss_db = root / "signal_strategy.db"
    linkage_db = root / "system_linkage.sqlite3"
    iter_root = root / "logs" / "fusion_iterations"

    report: Dict[str, Any] = {
        "root": str(root),
        "mode": "apply" if apply else "dry-run",
        "executed_at": datetime.now().isoformat(timespec="seconds"),
    }

    # 0. Apply 模式执行前先做热备
    if apply:
        backup_dir = root / "archives" / "hygiene_backups" / datetime.now().strftime("%Y%m%d_%H%M%S")
        backed_up: List[str] = []
        for dbp in (ts_db, ss_db):
            try:
                dst = _backup_sqlite_safe(dbp, backup_dir)
                if dst:
                    backed_up.append(str(dst))
            except Exception as exc:
                report["backup_error"] = f"{dbp.name}: {exc}"
                return report
        report["backups"] = backed_up

    # 1. signal_performance_journal 去重 + T+1/T+3 结算
    from trading_kernel.engine.strategy_self_evolution import (
        StrategySelfEvolution,
        build_local_price_lookup,
    )
    if ts_db.is_file():
        if not apply:
            with sqlite3.connect(f"file:{ts_db}?mode=ro", uri=True, timeout=5.0) as conn:
                total = int(conn.execute("SELECT COUNT(*) FROM signal_performance_journal").fetchone()[0])
                uniq = int(conn.execute(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT DISTINCT
                            CASE WHEN length(timestamp) >= 10 THEN substr(timestamp,1,10)
                                 ELSE substr(COALESCE(created_at,''),1,10) END,
                            code, setup
                        FROM signal_performance_journal
                    )
                    """
                ).fetchone()[0])
                pending = int(conn.execute(
                    "SELECT COUNT(*) FROM signal_performance_journal WHERE status IN ('PENDING','T1_EVALUATED')"
                ).fetchone()[0])
                report["signal_performance_journal"] = {
                    "before_rows": total,
                    "estimated_unique_rows": uniq,
                    "estimated_delete_rows": total - uniq,
                    "pending_rows": pending,
                }
        else:
            sse = StrategySelfEvolution(ts_db)
            dedup_res = sse.cleanup_duplicates(vacuum=False)
            price_lookup = build_local_price_lookup(str(root))
            settle_res = sse.settle_pending_signals(
                price_lookup=price_lookup,
                force_resettel=force_resettel,
            )
            win_rates = sse.evaluate_strategy_win_rates(sample_size=1000, ttl_sec=0.0)
            report["signal_performance_journal"] = {
                "cleanup": dedup_res,
                "settlement": settle_res,
                "strategy_stats": win_rates,
            }

        # 2. live_signal_history 清理
        if not apply:
            with sqlite3.connect(f"file:{ts_db}?mode=ro", uri=True, timeout=5.0) as conn:
                from datetime import timedelta
                cutoff_day = (datetime.now() - timedelta(days=max(1, int(keep_days)))).strftime("%Y-%m-%d")
                tot = int(conn.execute("SELECT COUNT(*) FROM live_signal_history").fetchone()[0])
                old_tot = int(conn.execute(
                    "SELECT COUNT(*) FROM live_signal_history WHERE substr(timestamp,1,10) < ?",
                    (cutoff_day,),
                ).fetchone()[0])
                report["live_signal_history"] = {
                    "before_rows": tot,
                    "older_than_keep_days_rows": old_tot,
                    "cutoff_day": cutoff_day,
                }
        else:
            from trading_logger import TradingLogger
            tl = TradingLogger(str(ts_db))
            report["live_signal_history"] = tl.cleanup_live_signal_history(
                keep_full_days=keep_days, dry_run=False
            )

        if apply and vacuum:
            size_before = ts_db.stat().st_size
            try:
                with sqlite3.connect(str(ts_db), timeout=5.0) as conn:
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.OperationalError:
                        pass
                    conn.execute("VACUUM")
                size_after = ts_db.stat().st_size
                report["trading_signals_db_vacuum"] = {
                    "before_mb": round(size_before / 1e6, 2),
                    "after_mb": round(size_after / 1e6, 2),
                }
            except sqlite3.OperationalError as exc:
                report["trading_signals_db_vacuum"] = {
                    "skipped": True,
                    "reason": "database_locked_by_running_process",
                    "detail": str(exc),
                    "hint": "检测到主程序正在运行占用WAL，已完成事务内清理结算；关闭主程序后重跑 --vacuum 可回收物理磁盘空间",
                }

    # 3. signal_message 脏时间戳修复
    report["signal_message"] = _fix_signal_message_timestamps(ss_db, dry_run=not apply)

    # 4. fusion_iterations 次日结算与僵尸 running 清理
    if not skip_iterations and iter_root.is_dir():
        if not apply:
            total_runs = 0
            complete_unsettled = 0
            stale_running = 0
            for rd in iter_root.iterdir():
                mf = rd / "manifest.json"
                if not rd.is_dir() or not mf.is_file():
                    continue
                total_runs += 1
                try:
                    m = json.loads(mf.read_text(encoding="utf-8"))
                    if m.get("status") == "running" and not list(rd.glob("*.json.gz")):
                        stale_running += 1
                    elif m.get("status") == "complete":
                        for c in (m.get("completed") or []):
                            if not (c.get("summary") or {}).get("next_day"):
                                complete_unsettled += 1
                except Exception:
                    pass
            report["fusion_iterations"] = {
                "total_runs": total_runs,
                "unsettled_day_entries": complete_unsettled,
                "stale_running_dirs": stale_running,
            }
        else:
            from ats.fusion.replay import DayReplay, ReplayConfig
            from ats.fusion.iteration import settle_pending_iterations
            rp = DayReplay(config=ReplayConfig(
                top_n=600, step=1, persist_context=False,
                market_path=os.devnull, use_production_history=False,
                history_root=str(root),
            ))
            report["fusion_iterations"] = settle_pending_iterations(
                output_root=str(iter_root),
                replay=rp if rp.cache else None,
                max_days=60,
                mark_stale_running_hours=12.0,
            )

    # 5. system_linkage migration-backup 滚动清理
    backups = sorted(
        root.glob("system_linkage.sqlite3.migration-backup-*.sqlite3"),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    if not apply:
        report["linkage_migration_backups"] = {
            "total": len(backups),
            "would_delete": max(0, len(backups) - keep_linkage_backups),
            "would_keep": min(len(backups), keep_linkage_backups),
        }
    else:
        from linkage_storage import _prune_migration_backups
        removed = _prune_migration_backups(linkage_db, keep=keep_linkage_backups)
        report["linkage_migration_backups"] = {
            "before": len(backups),
            "removed": removed,
            "kept": max(0, len(backups) - removed),
        }

    # 6. paper_account_state.json 只读体检
    report["paper_account_audit"] = _audit_paper_account_readonly(root)

    # 7. 统一台账 V2 信号红黑榜记分卡刷新 & Spool 归并
    if with_scorecard:
        from ats.unified_signal_ledger import UnifiedSignalLedger, _is_pytest as _ul_is_pytest
        ledger_db = root / "logs" / "signal_tracking" / "unified_ledger.db"
        ledger = UnifiedSignalLedger() if (_ul_is_pytest() and not apply) else UnifiedSignalLedger(db_path=ledger_db)
        report["spool_ingest"] = ledger.ingest_spools()
        if ss_db.is_file():
            report["route_scorecard"] = ledger.refresh_route_scorecard_from_signal_db(ss_db, root)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="TK/ATS 数据黑洞清理与 T+1/T+3 自动结算工具")
    parser.add_argument("--root", default="", help="目标运行根目录（默认自动探测 get_app_root()）")
    parser.add_argument("--apply", action="store_true", help="真正执行修改（未传此参数时默认 dry-run 只读预览）")
    parser.add_argument("--dry-run", action="store_true", help="仅只读预览，不写入")
    parser.add_argument("--vacuum", action="store_true", help="apply 模式下对 trading_signals.db 执行 VACUUM 压缩")
    parser.add_argument("--keep-days", type=int, default=60, help="live_signal_history 完整保留最近天数")
    parser.add_argument("--skip-iterations", action="store_true", help="跳过 fusion_iterations 结算")
    parser.add_argument("--force-resettle", action="store_true", help="强制按校准后的严格T+1逻辑重算全部历史绩效")
    parser.add_argument("--scorecard", action="store_true", help="计算并输出近14日信号源T+1/T+3红黑榜记分卡")
    args, _ = parser.parse_known_args(argv)

    target_root = args.root.strip()
    if not target_root:
        from sys_utils import get_app_root
        target_root = get_app_root()

    do_apply = bool(args.apply and not args.dry_run)
    res = run_hygiene_and_settlement(
        target_root,
        apply=do_apply,
        vacuum=bool(args.vacuum),
        keep_days=args.keep_days,
        skip_iterations=bool(args.skip_iterations),
        force_resettel=bool(args.force_resettle),
        with_scorecard=bool(args.scorecard),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


_HYGIENE_CLI_FLAGS = frozenset({"--db-hygiene", "-db-hygiene"})
_HYGIENE_QUICK_FLAGS = frozenset({"--hygiene-clean", "-hygiene-clean"})


def dispatch_tk_cli(argv: List[str]) -> Optional[int]:
    """供 instock_MonitorTK EXE 极早期无 GUI 转发调用；未命中清理参数返回 None。"""
    args_list = list(argv or ())
    is_quick = any(a in _HYGIENE_QUICK_FLAGS for a in args_list)
    is_full = any(a in _HYGIENE_CLI_FLAGS for a in args_list)
    if not (is_quick or is_full):
        return None

    forwarded = [
        a for a in args_list
        if a not in _HYGIENE_CLI_FLAGS and a not in _HYGIENE_QUICK_FLAGS
    ]
    if is_quick and "--dry-run" not in forwarded:
        for flag in ("--apply", "--vacuum", "--scorecard"):
            if flag not in forwarded:
                forwarded.append(flag)
    return main(forwarded)


if __name__ == "__main__":
    raise SystemExit(main())
