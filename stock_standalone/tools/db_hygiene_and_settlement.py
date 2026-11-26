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
import gc
import json
import os
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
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
    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
    out = sqlite3.connect(str(dst))
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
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


def _prune_table_by_date(
    db_path: Path,
    table: str,
    date_col: str,
    cutoff_day: str,
    dry_run: bool,
) -> Dict[str, Any]:
    """按日期列清理超期历史流水表（表或列不存在时安全跳过）。"""
    if not db_path.is_file():
        return {"present": False}
    mode = f"file:{db_path}?mode=ro" if dry_run else str(db_path)
    try:
        with sqlite3.connect(mode, uri=dry_run, timeout=5.0) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                return {"present": False}
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
            if date_col not in cols:
                return {"present": True, "skipped": True, "reason": f"missing_col:{date_col}"}

            total = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            old_cnt = int(
                conn.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE length(trim(COALESCE("{date_col}", \'\'))) >= 10 '
                    f'AND substr(trim("{date_col}"), 1, 10) < ?',
                    (cutoff_day,),
                ).fetchone()[0]
            )
            deleted = 0
            if not dry_run and old_cnt > 0:
                conn.execute(
                    f'DELETE FROM "{table}" WHERE length(trim(COALESCE("{date_col}", \'\'))) >= 10 '
                    f'AND substr(trim("{date_col}"), 1, 10) < ?',
                    (cutoff_day,),
                )
                conn.commit()
                deleted = old_cnt
            return {
                "present": True,
                "cutoff_day": cutoff_day,
                "before_rows": total,
                "older_rows": old_cnt,
                "deleted_rows": deleted,
                "after_rows": total - deleted,
            }
    except sqlite3.OperationalError as exc:
        return {"present": True, "skipped": True, "reason": str(exc)}


def _release_local_sqlite_handles(db_path: Path) -> None:
    """释放当前进程内通过 SQLiteConnectionManager 等持有的 WAL/mmap 连接，解除自锁。"""
    target = os.path.normcase(os.path.abspath(str(db_path)))
    mgr_cls = None
    try:
        if "db_utils" in sys.modules:
            mgr_cls = getattr(sys.modules["db_utils"], "SQLiteConnectionManager", None)
        else:
            from db_utils import SQLiteConnectionManager as mgr_cls
    except Exception:
        mgr_cls = None

    if mgr_cls is not None and hasattr(mgr_cls, "_instances"):
        lock = getattr(mgr_cls, "_lock", None)
        keys_to_pop: List[str] = []
        managers: List[Any] = []
        if lock is not None:
            lock.acquire()
        try:
            for k, mgr in list(mgr_cls._instances.items()):
                try:
                    m_path = os.path.normcase(os.path.abspath(str(getattr(mgr, "db_path", k))))
                except Exception:
                    m_path = ""
                if m_path == target:
                    keys_to_pop.append(k)
                    managers.append(mgr)
            for k in keys_to_pop:
                mgr_cls._instances.pop(k, None)
        finally:
            if lock is not None:
                lock.release()

        for mgr in managers:
            try:
                loc = getattr(mgr, "local", None)
                c = getattr(loc, "conn", None) if loc is not None else None
                if c is not None:
                    try:
                        c.execute("PRAGMA mmap_size=0")
                    except Exception:
                        pass
                if hasattr(mgr, "close_thread_connection"):
                    mgr.close_thread_connection()
            except Exception:
                pass
    gc.collect()


def _vacuum_and_truncate_sqlite(db_path: Path) -> Dict[str, Any]:
    """先释放本进程 mmap/WAL 句柄并切 DELETE 执行 VACUUM 以真正截断 Windows 文件尾部死空间。"""
    if not db_path.is_file():
        return {"present": False}
    _release_local_sqlite_handles(db_path)
    size_before = db_path.stat().st_size
    conn: Optional[sqlite3.Connection] = None
    orig_mode = "wal"
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            conn.execute("PRAGMA mmap_size=0")
        except sqlite3.OperationalError:
            pass
        orig_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "").lower()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
        if orig_mode == "wal":
            try:
                conn.execute("PRAGMA journal_mode=DELETE")
            except sqlite3.OperationalError:
                pass
        conn.execute("VACUUM")
        if orig_mode == "wal":
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
    except sqlite3.OperationalError as exc:
        return {
            "skipped": True,
            "reason": "database_locked_by_running_process",
            "detail": str(exc),
            "hint": "检测到主程序或衍生子进程仍在运行占用WAL，已完成事务内清理；彻底退出全部关联进程后重跑 --vacuum 可释放尾部空间",
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        gc.collect()

    size_after = db_path.stat().st_size
    after_mb = round(size_after / 1048576.0, 2)
    logical_mb = after_mb
    try:
        ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            pc = int(ro.execute("PRAGMA page_count").fetchone()[0] or 0)
            ps = int(ro.execute("PRAGMA page_size").fetchone()[0] or 4096)
            logical_mb = round((pc * ps) / 1048576.0, 2)
        finally:
            ro.close()
    except Exception:
        pass

    # 若主文件尾部仍有超过 5MB 未被原地截断的死空间，改用 VACUUM INTO 写出全新紧凑库后原子替换
    if (after_mb - logical_mb) > 5.0:
        tmp_compact = db_path.with_name(f".{db_path.name}.compact_tmp")
        try:
            if tmp_compact.exists():
                tmp_compact.unlink()
            c_into = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                c_into.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                escaped = str(tmp_compact).replace("'", "''")
                c_into.execute(f"VACUUM INTO '{escaped}'")
            finally:
                c_into.close()
            gc.collect()

            if orig_mode == "wal":
                c_wal = sqlite3.connect(str(tmp_compact), timeout=5.0)
                try:
                    c_wal.execute("PRAGMA journal_mode=WAL")
                finally:
                    c_wal.close()

            os.replace(tmp_compact, db_path)
            for suffix in ("-wal", "-shm"):
                side = Path(str(db_path) + suffix)
                if side.is_file():
                    try:
                        side.unlink()
                    except OSError:
                        pass
            size_after = db_path.stat().st_size
            after_mb = round(size_after / 1048576.0, 2)
        except Exception as exc:
            logger.debug if "logger" in globals() else None
            _ = exc
            if tmp_compact.exists():
                try:
                    tmp_compact.unlink()
                except OSError:
                    pass

    res: Dict[str, Any] = {
        "before_mb": round(size_before / 1048576.0, 2),
        "after_mb": after_mb,
        "logical_mb": logical_mb,
    }
    if (after_mb - logical_mb) > 5.0:
        res["unreclaimed_tail_mb"] = round(after_mb - logical_mb, 2)
        res["hint"] = "文件尾部仍有未截断死空间，说明仍有外部进程（如 TK/ATS 及其子进程）持有文件句柄，退出后重跑即可截断"
    return res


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

        # 2b. 彻底瘦身超期流水表（永久保留 trade_records / signal_performance_journal / live_blacklist / voice_alerts）
        cutoff_keep = (datetime.now() - timedelta(days=max(1, int(keep_days)))).strftime("%Y-%m-%d")
        cutoff_live_hard = (datetime.now() - timedelta(days=max(180, int(keep_days) * 3))).strftime("%Y-%m-%d")
        report["live_signal_history_hard_prune"] = _prune_table_by_date(
            ts_db, "live_signal_history", "timestamp", cutoff_live_hard, dry_run=not apply
        )
        report["signal_history_prune"] = _prune_table_by_date(
            ts_db, "signal_history", "date", cutoff_keep, dry_run=not apply
        )
        report["selection_history_prune"] = _prune_table_by_date(
            ts_db, "selection_history", "date", cutoff_keep, dry_run=not apply
        )

        if apply and vacuum:
            report["trading_signals_db_vacuum"] = _vacuum_and_truncate_sqlite(ts_db)

    # 3. signal_message 脏时间戳修复 + signal_strategy.db 超期历史清理与压缩
    # （永久保留 follow_record / hot_stock_watchlist / follow_queue / signal_counts）
    report["signal_message"] = _fix_signal_message_timestamps(ss_db, dry_run=not apply)
    if ss_db.is_file():
        cutoff_keep_ss = (datetime.now() - timedelta(days=max(1, int(keep_days)))).strftime("%Y-%m-%d")
        report["signal_message_prune"] = _prune_table_by_date(
            ss_db, "signal_message", "timestamp", cutoff_keep_ss, dry_run=not apply
        )
        report["mock_trade_log_prune"] = _prune_table_by_date(
            ss_db, "mock_trade_log", "date", cutoff_keep_ss, dry_run=not apply
        )
        if apply and vacuum:
            report["signal_strategy_db_vacuum"] = _vacuum_and_truncate_sqlite(ss_db)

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
            ts_arg = ts_db if ts_db.is_file() else None
            report["events_backfill"] = ledger.backfill_events_from_signal_db(
                ss_db,
                lookback_days=14,
                trading_signals_db=ts_arg,
            )
            if ts_arg is not None:
                report["price_repair"] = ledger.repair_missing_prices_from_trading_db(
                    trading_signals_db=ts_arg,
                )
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
