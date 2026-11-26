# -*- coding: utf-8 -*-
"""
Strategy Self Evolution Engine (策略自适应自我进化引擎)

1. 在线与离线闭环追溯买入信号的 T+1、T+3 实际表现绩效（严格防重复入账）
2. 自动评估策略 Setup 近期胜率 (Win Rate) 与盈亏比 (Profit-Loss Ratio)
3. 实施动态权重调优与线上自动熔断/降级 (Auto Throttling & Blacklisting)
4. 防止失灵策略重复盲买与 Write-Only 数据黑洞
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pandas as pd
from logger_utils import LoggerFactory

logger = LoggerFactory.getLogger("StrategySelfEvolution")

_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_TIME_ONLY_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")


def get_default_db_path() -> Path:
    """自适应获取 trading_signals.db 路径，完美兼容 Nuitka 打包与源码开发环境"""
    try:
        from sys_utils import get_app_root
        return Path(get_app_root()) / "trading_signals.db"
    except Exception:
        app_root = os.environ.get("INSTOCK_APP_ROOT")
        if app_root:
            return Path(app_root) / "trading_signals.db"
        return Path(__file__).resolve().parent.parent.parent / "trading_signals.db"


DEFAULT_DB_PATH = get_default_db_path()


def normalize_signal_timestamp(timestamp: Any, created_at: Any = None) -> Tuple[str, str]:
    """将信号时间戳标准化为 (trade_date 'YYYY-MM-DD', full_ts 'YYYY-MM-DD HH:MM:SS')。"""
    ts_str = str(timestamp or "").strip()
    created_str = str(created_at or "").strip()
    m = _DATE_PREFIX_RE.match(ts_str)
    if m:
        day = m.group(1)
        return day, ts_str[:19]
    day = ""
    if created_str:
        m_c = _DATE_PREFIX_RE.match(created_str)
        if m_c:
            day = m_c.group(1)
    if not day:
        day = datetime.now().strftime("%Y-%m-%d")
    if _TIME_ONLY_RE.match(ts_str):
        return day, f"{day} {ts_str}"
    if ts_str:
        return day, f"{day} {ts_str}"[:19]
    return day, datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def build_local_price_lookup(replay_root: Optional[str] = None) -> Callable[[str, str], Optional[Dict[str, float]]]:
    """构建只读本地 T+1 / T+3 查价器：优先分钟缓存聚合，缺失日期降级本地通达信日线。"""
    minute_daily_cache: Dict[str, Tuple[List[str], Dict[str, Tuple[float, float]]]] = {}
    minute_loaded = False
    tdx_daily_cache: Dict[str, pd.DataFrame] = {}

    def _load_minute_daily() -> None:
        nonlocal minute_loaded
        if minute_loaded:
            return
        minute_loaded = True
        try:
            from ats.fusion.replay import DayReplay, ReplayConfig
            rp = DayReplay(config=ReplayConfig(
                top_n=10,
                step=5,
                persist_context=False,
                market_path=os.devnull,
                use_production_history=False,
                history_root=replay_root or "",
            ))
            if not rp.cache:
                return
            for raw_code, arr in rp.cache.items():
                if arr is None or len(arr) == 0:
                    continue
                code = str(raw_code).zfill(6)
                times = arr["time"].astype("int64")
                highs = arr["high"]
                closes = arr["close"]
                day_map: Dict[str, Tuple[float, float]] = {}
                # 按本地时间转换交易日并聚合日高/日收
                for ts_val, hi_val, cl_val in zip(times, highs, closes):
                    if cl_val <= 0 or hi_val <= 0:
                        continue
                    d_str = time.strftime("%Y-%m-%d", time.localtime(int(ts_val)))
                    prev = day_map.get(d_str)
                    if prev is None:
                        day_map[d_str] = (float(hi_val), float(cl_val))
                    else:
                        day_map[d_str] = (max(prev[0], float(hi_val)), float(cl_val))
                if day_map:
                    minute_daily_cache[code] = (sorted(day_map.keys()), day_map)
        except Exception as exc:
            logger.debug("加载本地分钟缓存用于结算跳过: %s", exc)

    def _lookup_tdx(code: str, trade_date: str, today: str) -> Optional[Dict[str, float]]:
        df = tdx_daily_cache.get(code)
        if df is None:
            try:
                from JSONData import tdx_data_Day as tdd
                raw = tdd.get_tdx_Exp_day_to_df(code, dl=240) if hasattr(tdd, "get_tdx_Exp_day_to_df") else None
                if raw is None or (isinstance(raw, pd.DataFrame) and raw.empty):
                    tdx_daily_cache[code] = pd.DataFrame()
                    return None
                raw = raw.copy()
                if "date" in raw.columns:
                    raw["__day"] = raw["date"].astype(str).str.slice(0, 10)
                else:
                    raw["__day"] = raw.index.astype(str).str.slice(0, 10)
                raw = raw.sort_values("__day")
                tdx_daily_cache[code] = raw
                df = raw
            except Exception:
                tdx_daily_cache[code] = pd.DataFrame()
                return None
        if df is None or df.empty:
            return None
        # 必须确保信号当日在日线中存在（保证 later.iloc[0] 确为严格下一交易日 T+1，而非跨月残留第一天）
        same_day = df[df["__day"] == trade_date]
        if same_day.empty:
            return None
        later = df[(df["__day"] > trade_date) & (df["__day"] <= today)]
        if later.empty:
            return None
        t1_row = later.iloc[0]
        t1_high = float(t1_row.get("high") or 0.0)
        t1_close = float(t1_row.get("close") or 0.0)
        if t1_high <= 0 or t1_close <= 0:
            return None
        res: Dict[str, float] = {
            "t1_high": t1_high,
            "t1_close": t1_close,
            "day0_close": float(same_day.iloc[-1].get("close") or 0.0),
        }
        if len(later) >= 3:
            sub3 = later.iloc[:3]
            res["t3_high"] = float(sub3["high"].max())
            res["t3_close"] = float(sub3.iloc[-1]["close"])
        return res

    def _lookup(code: str, trade_date: str, today: str) -> Optional[Dict[str, float]]:
        code_norm = str(code).strip().zfill(6)
        _load_minute_daily()
        entry = minute_daily_cache.get(code_norm)
        if entry is not None:
            days_sorted, day_map = entry
            # 只有当 trade_date 本身存在于连续分钟缓存范围内时，才可从分钟缓存定位严格 T+1
            if trade_date in day_map:
                later_days = [d for d in days_sorted if trade_date < d <= today]
                if later_days:
                    t1_h, t1_c = day_map[later_days[0]]
                    if t1_h > 0 and t1_c > 0:
                        out: Dict[str, float] = {"t1_high": t1_h, "t1_close": t1_c}
                        if len(later_days) >= 3:
                            sub3 = later_days[:3]
                            out["t3_high"] = max(day_map[d][0] for d in sub3)
                            out["t3_close"] = day_map[sub3[-1]][1]
                        return out
        return _lookup_tdx(code_norm, trade_date, today)

    return _lookup


class StrategySelfEvolution:
    """策略自适应与绩效闭环追踪器"""

    def __init__(self, db_path: Path | str | None = None):
        if db_path is None:
            db_path = DEFAULT_DB_PATH
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._recorded_keys: Set[Tuple[str, str, str]] = set()
        self._win_rate_cache: Dict[int, Tuple[float, Dict[str, Dict[str, Any]]]] = {}
        self._ensure_table_exists()

    def _get_connection(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=5.0)

    def _ensure_table_exists(self) -> None:
        """确保 signal_performance_journal 绩效追踪表及去重索引存在"""
        try:
            if not self.db_path.parent.exists():
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS signal_performance_journal (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        code TEXT NOT NULL,
                        name TEXT,
                        setup TEXT NOT NULL,
                        mining_score REAL DEFAULT 0.0,
                        entry_price REAL NOT NULL,
                        t1_high_price REAL,
                        t1_close_price REAL,
                        t3_high_price REAL,
                        t3_close_price REAL,
                        t1_max_pnl_pct REAL,
                        t1_close_pnl_pct REAL,
                        t3_max_pnl_pct REAL,
                        t3_close_pnl_pct REAL,
                        is_win INTEGER DEFAULT 0,
                        status TEXT DEFAULT 'PENDING',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_spj_status_code ON signal_performance_journal(status, code);"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_spj_code_setup_ts ON signal_performance_journal(code, setup, timestamp);"
                )
                conn.commit()
        except Exception as e:
            logger.error(f"初始化 signal_performance_journal 数据表失败: {e}")

    def record_signal(
        self,
        timestamp: str,
        code: str,
        name: str,
        setup: str,
        entry_price: float,
        mining_score: float = 0.0
    ) -> bool:
        """记录产生的买入信号以便后续追溯绩效（按 交易日+代码+策略 严格去重）。"""
        code_norm = str(code or "").strip()
        setup_norm = str(setup or "").strip()
        if not code_norm or not setup_norm:
            return False
        try:
            price_val = float(entry_price)
        except (TypeError, ValueError):
            return False
        if price_val <= 0:
            return False

        trade_date, full_ts = normalize_signal_timestamp(timestamp)
        dedup_key = (trade_date, code_norm, setup_norm)

        with self._lock:
            if dedup_key in self._recorded_keys:
                return False
            # 防止内存无限增长
            if len(self._recorded_keys) > 20000:
                self._recorded_keys = {k for k in self._recorded_keys if k[0] == trade_date}
            try:
                with self._get_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        """
                        SELECT 1 FROM signal_performance_journal
                        WHERE code = ? AND setup = ?
                          AND (
                                substr(timestamp, 1, 10) = ?
                                OR (length(timestamp) <= 8 AND substr(COALESCE(created_at, ''), 1, 10) = ?)
                              )
                        LIMIT 1
                        """,
                        (code_norm, setup_norm, trade_date, trade_date),
                    )
                    if cursor.fetchone() is not None:
                        self._recorded_keys.add(dedup_key)
                        return False

                    cursor.execute(
                        """
                        INSERT INTO signal_performance_journal (
                            timestamp, code, name, setup, mining_score, entry_price, status
                        ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING')
                        """,
                        (full_ts, code_norm, name, setup_norm, float(mining_score or 0.0), price_val),
                    )
                    conn.commit()
                    self._recorded_keys.add(dedup_key)
                    return True
            except Exception as e:
                logger.error(f"记录信号失败 ({code_norm}/{setup_norm}): {e}")
                return False

    def cleanup_duplicates(self, vacuum: bool = False) -> Dict[str, Any]:
        """清理历史重复刷屏记录：按 (交易日, 代码, 策略) 仅保留已结算/最早唯一行，并补全无日期时间戳。"""
        with self._lock:
            with self._get_connection() as conn:
                cur = conn.cursor()
                before_rows = int(cur.execute("SELECT COUNT(*) FROM signal_performance_journal").fetchone()[0])
                if before_rows == 0:
                    return {"before_rows": 0, "after_rows": 0, "deleted_rows": 0, "unique_keys": 0, "fixed_timestamps": 0}

                # 1. 对缺失日期前缀的旧行补齐 created_at 日期
                cur.execute("""
                    UPDATE signal_performance_journal
                    SET timestamp = substr(created_at, 1, 10) || ' ' || timestamp
                    WHERE length(timestamp) <= 8
                      AND created_at IS NOT NULL
                      AND length(created_at) >= 10
                """)
                fixed_timestamps = int(cur.rowcount or 0)

                # 2. 按 (交易日, 代码, 策略) 选出每组保留的唯一 id（优先已结算，其次最早 id）
                cur.execute("""
                    CREATE TEMP TABLE IF NOT EXISTS _spj_keep_ids (id INTEGER PRIMARY KEY)
                """)
                cur.execute("DELETE FROM _spj_keep_ids")
                cur.execute("""
                    INSERT INTO _spj_keep_ids(id)
                    SELECT keep_id FROM (
                        SELECT id AS keep_id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY substr(timestamp, 1, 10), code, setup
                                   ORDER BY CASE status WHEN 'EVALUATED' THEN 0 WHEN 'T1_EVALUATED' THEN 1 ELSE 2 END, id ASC
                               ) AS rn
                        FROM signal_performance_journal
                    ) WHERE rn = 1
                """)
                unique_keys = int(cur.execute("SELECT COUNT(*) FROM _spj_keep_ids").fetchone()[0])

                cur.execute("""
                    DELETE FROM signal_performance_journal
                    WHERE id NOT IN (SELECT id FROM _spj_keep_ids)
                """)
                deleted_rows = int(cur.rowcount or 0)
                cur.execute("DROP TABLE IF EXISTS _spj_keep_ids")
                conn.commit()

                after_rows = int(cur.execute("SELECT COUNT(*) FROM signal_performance_journal").fetchone()[0])

                if vacuum and deleted_rows > 0:
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except Exception:
                        pass
                    conn.execute("VACUUM")

                self._recorded_keys.clear()
                self._win_rate_cache.clear()
                return {
                    "before_rows": before_rows,
                    "after_rows": after_rows,
                    "deleted_rows": deleted_rows,
                    "unique_keys": unique_keys,
                    "fixed_timestamps": fixed_timestamps,
                }

    def update_performance(
        self,
        record_id: int,
        t1_high: float,
        t1_close: float,
        t3_high: Optional[float] = 0.0,
        t3_close: Optional[float] = 0.0,
        *,
        status_override: Optional[str] = None,
    ) -> bool:
        """更新信号的真实 T+1 / T+3 价格绩效（支持 T+1 先结再等 T+3 补齐）。"""
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT entry_price FROM signal_performance_journal WHERE id = ?", (record_id,))
                row = cursor.fetchone()
                if not row or float(row[0] or 0) <= 0:
                    return False

                entry_price = float(row[0])
                t1_h = float(t1_high or 0.0)
                t1_c = float(t1_close or 0.0)
                if t1_h <= 0 or t1_c <= 0:
                    return False

                t1_max_pnl = round(((t1_h - entry_price) / entry_price) * 100.0, 2)
                t1_close_pnl = round(((t1_c - entry_price) / entry_price) * 100.0, 2)

                has_t3 = bool(t3_high and float(t3_high) > 0 and t3_close and float(t3_close) > 0)
                t3_h_val = float(t3_high) if has_t3 else None
                t3_c_val = float(t3_close) if has_t3 else None
                t3_max_pnl = round(((float(t3_high) - entry_price) / entry_price) * 100.0, 2) if has_t3 else None
                t3_close_pnl = round(((float(t3_close) - entry_price) / entry_price) * 100.0, 2) if has_t3 else None

                # A 股 T+1 胜负口径：次日收盘净赚 >= 0.15% 覆盖成本，或次日冲高 >= 2% 且收盘未跌破 -1%
                is_win = 1 if (t1_close_pnl >= 0.15 or (t1_max_pnl >= 2.0 and t1_close_pnl > -1.0)) else 0
                next_status = status_override or ("EVALUATED" if has_t3 else "T1_EVALUATED")

                cursor.execute(
                    """
                    UPDATE signal_performance_journal SET
                        t1_high_price = ?,
                        t1_close_price = ?,
                        t3_high_price = COALESCE(?, t3_high_price),
                        t3_close_price = COALESCE(?, t3_close_price),
                        t1_max_pnl_pct = ?,
                        t1_close_pnl_pct = ?,
                        t3_max_pnl_pct = COALESCE(?, t3_max_pnl_pct),
                        t3_close_pnl_pct = COALESCE(?, t3_close_pnl_pct),
                        is_win = ?,
                        status = ?
                    WHERE id = ?
                    """,
                    (
                        t1_h, t1_c, t3_h_val, t3_c_val,
                        t1_max_pnl, t1_close_pnl, t3_max_pnl, t3_close_pnl,
                        is_win, next_status, record_id,
                    ),
                )
                conn.commit()
                self._win_rate_cache.clear()
                return True
        except Exception as e:
            logger.error(f"更新绩效失败 ID={record_id}: {e}")
            return False

    def settle_pending_signals(
        self,
        price_lookup: Optional[Callable[..., Optional[Dict[str, float]]]] = None,
        today: Optional[str] = None,
        max_batch: int = 5000,
        force_resettel: bool = False,
    ) -> Dict[str, Any]:
        """自动批量回填待结算信号（PENDING -> T1_EVALUATED -> EVALUATED），严格不看未来数据。"""
        today_str = today or datetime.now().strftime("%Y-%m-%d")
        lookup = price_lookup or build_local_price_lookup()

        with self._lock:
            where_clause = "1=1" if force_resettel else "status IN ('PENDING', 'T1_EVALUATED')"
            with self._get_connection() as conn:
                rows = conn.execute(
                    f"""
                    SELECT id, timestamp, code, entry_price, status, created_at
                    FROM signal_performance_journal
                    WHERE {where_clause}
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (int(max_batch),),
                ).fetchall()

            scanned = len(rows)
            settled_t1 = 0
            settled_full = 0
            skipped_immature = 0
            skipped_no_data = 0
            updates: List[Tuple[Any, ...]] = []

            for rec_id, ts_raw, code, entry_px, cur_status, created_at in rows:
                trade_date, _ = normalize_signal_timestamp(ts_raw, created_at)
                if trade_date >= today_str:
                    skipped_immature += 1
                    continue
                entry_price = float(entry_px or 0.0)
                if entry_price <= 0:
                    skipped_no_data += 1
                    continue
                try:
                    # 兼容 2 参 (code, trade_date) 与 3 参 (code, trade_date, today)
                    try:
                        px_info = lookup(str(code).zfill(6), trade_date, today_str)
                    except TypeError:
                        px_info = lookup(str(code).zfill(6), trade_date)
                except Exception:
                    px_info = None

                if not px_info:
                    skipped_no_data += 1
                    continue

                t1_h = float(px_info.get("t1_high") or 0.0)
                t1_c = float(px_info.get("t1_close") or 0.0)
                if t1_h <= 0 or t1_c <= 0:
                    skipped_no_data += 1
                    continue

                t3_h = px_info.get("t3_high")
                t3_c = px_info.get("t3_close")
                # 除权重标定保护：如果当日同源收盘价与实时入场价偏差超过 25%，按同比例校准 T+1/T+3 价格尺度
                day0_c = float(px_info.get("day0_close") or 0.0)
                if day0_c > 0 and abs(entry_price / day0_c - 1.0) > 0.25:
                    scale = entry_price / day0_c
                    t1_h = round(t1_h * scale, 4)
                    t1_c = round(t1_c * scale, 4)
                    if t3_h and float(t3_h) > 0:
                        t3_h = round(float(t3_h) * scale, 4)
                    if t3_c and float(t3_c) > 0:
                        t3_c = round(float(t3_c) * scale, 4)

                has_t3 = bool(t3_h and float(t3_h) > 0 and t3_c and float(t3_c) > 0)

                if not force_resettel and cur_status == "T1_EVALUATED" and not has_t3:
                    skipped_immature += 1
                    continue

                t1_max_pnl = round(((t1_h - entry_price) / entry_price) * 100.0, 2)
                t1_close_pnl = round(((t1_c - entry_price) / entry_price) * 100.0, 2)
                t3_h_val = float(t3_h) if has_t3 else None
                t3_c_val = float(t3_c) if has_t3 else None
                t3_max_pnl = round(((float(t3_h) - entry_price) / entry_price) * 100.0, 2) if has_t3 else None
                t3_close_pnl = round(((float(t3_c) - entry_price) / entry_price) * 100.0, 2) if has_t3 else None
                is_win = 1 if (t1_close_pnl >= 0.15 or (t1_max_pnl >= 2.0 and t1_close_pnl > -1.0)) else 0
                next_status = "EVALUATED" if has_t3 else "T1_EVALUATED"

                updates.append((
                    t1_h, t1_c, t3_h_val, t3_c_val,
                    t1_max_pnl, t1_close_pnl, t3_max_pnl, t3_close_pnl,
                    is_win, next_status, rec_id,
                ))
                if has_t3:
                    settled_full += 1
                else:
                    settled_t1 += 1

            if updates:
                with self._get_connection() as conn:
                    conn.executemany(
                        """
                        UPDATE signal_performance_journal SET
                            t1_high_price = ?,
                            t1_close_price = ?,
                            t3_high_price = COALESCE(?, t3_high_price),
                            t3_close_price = COALESCE(?, t3_close_price),
                            t1_max_pnl_pct = ?,
                            t1_close_pnl_pct = ?,
                            t3_max_pnl_pct = COALESCE(?, t3_max_pnl_pct),
                            t3_close_pnl_pct = COALESCE(?, t3_close_pnl_pct),
                            is_win = ?,
                            status = ?
                        WHERE id = ?
                        """,
                        updates,
                    )
                    conn.commit()
                self._win_rate_cache.clear()

            return {
                "scanned": scanned,
                "settled_t1": settled_t1,
                "settled_full": settled_full,
                "skipped_immature": skipped_immature,
                "skipped_no_data": skipped_no_data,
            }

    def evaluate_strategy_win_rates(self, sample_size: int = 50, ttl_sec: float = 60.0) -> Dict[str, Dict[str, Any]]:
        """按策略 Setup 评估近期的实际胜率、盈亏比与收益期望（带轻量内存 TTL 缓存）。"""
        now_mono = time.monotonic()
        if ttl_sec > 0:
            cached = self._win_rate_cache.get(sample_size)
            if cached is not None and (now_mono - cached[0]) < ttl_sec:
                return cached[1]

        result: Dict[str, Dict[str, Any]] = {}
        try:
            with self._get_connection() as conn:
                query = """
                    SELECT setup,
                           COUNT(*) as total_count,
                           SUM(is_win) as win_count,
                           AVG(t1_close_pnl_pct) as avg_pnl,
                           AVG(CASE WHEN t1_close_pnl_pct > 0 THEN t1_close_pnl_pct END) as avg_win_pct,
                           AVG(CASE WHEN t1_close_pnl_pct < 0 THEN t1_close_pnl_pct END) as avg_loss_pct,
                           AVG(t3_close_pnl_pct) as t3_avg_pnl
                    FROM (
                        SELECT * FROM signal_performance_journal
                        WHERE status IN ('EVALUATED', 'T1_EVALUATED')
                        ORDER BY id DESC LIMIT ?
                    )
                    GROUP BY setup
                """
                df = pd.read_sql_query(query, conn, params=(int(sample_size),))
                for _, row in df.iterrows():
                    setup = str(row["setup"])
                    total = int(row["total_count"])
                    wins = int(row["win_count"]) if pd.notnull(row["win_count"]) else 0
                    avg_pnl = float(row["avg_pnl"]) if pd.notnull(row["avg_pnl"]) else 0.0
                    avg_win = float(row["avg_win_pct"]) if pd.notnull(row["avg_win_pct"]) else 0.0
                    avg_loss = float(row["avg_loss_pct"]) if pd.notnull(row["avg_loss_pct"]) else 0.0
                    t3_avg = float(row["t3_avg_pnl"]) if pd.notnull(row["t3_avg_pnl"]) else None
                    win_rate = round(wins / total, 4) if total > 0 else 0.5
                    pf = round(avg_win / abs(avg_loss), 2) if avg_loss < 0 and avg_win > 0 else None

                    result[setup] = {
                        "total_count": total,
                        "win_count": wins,
                        "win_rate": win_rate,
                        "avg_pnl_pct": round(avg_pnl, 2),
                        "avg_win_pct": round(avg_win, 2),
                        "avg_loss_pct": round(avg_loss, 2),
                        "profit_factor": pf,
                        "t3_avg_pnl_pct": round(t3_avg, 2) if t3_avg is not None else None,
                        "is_blacklisted": win_rate < 0.25 and total >= 5,
                        "threshold_adjustment": 0.15 if (win_rate < 0.40 and total >= 5) else 0.0,
                    }
        except Exception as e:
            logger.error(f"评估策略胜率异常: {e}")

        if ttl_sec > 0:
            self._win_rate_cache[sample_size] = (now_mono, result)
        return result

    def is_strategy_blacklisted(self, setup: str) -> Tuple[bool, str]:
        """判断某个策略 Setup 是否因近期胜率过低而触发线上熔断黑名单。"""
        stats = self.evaluate_strategy_win_rates(sample_size=30)
        if setup in stats:
            info = stats[setup]
            if info.get("is_blacklisted", False):
                reason = (
                    f"⚠️ [策略自动熔断] Setup={setup} 近期胜率仅 "
                    f"{info['win_rate']:.1%} (样本{info['total_count']}次), 触发黑名单禁买"
                )
                return True, reason
        return False, ""
