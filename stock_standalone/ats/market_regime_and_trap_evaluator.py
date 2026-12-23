# -*- coding: utf-8 -*-
"""
ats/market_regime_and_trap_evaluator.py — 市场生态与近 5~10 日诱多杀跌评估器

核心职责（纯只读、线程安全、零主线程阻塞）：
1. 兼容 Zstd 与标准 Pickle 的分钟 K 线缓存只读加载（带 (path, mtime, size) 缓存）；
2. 结合 market_pulse.db 历史广度与盘中实时 live_df，实时重算当日涨跌家数、温度与连跌天数，
   覆盖盘初静态 REPAIR 误判；
3. 计算全市场大涨股 (>= +5%) 次日低开率、大杀率 (<= -3%)、收红率及近 3 日均值；
4. 聚合 signal_strategy.db 与 unified_ledger.db 近 N 日各信号路线的次日低开/杀跌/诱多/T+1/T+3 体检，
   输出三态生态灯 (RED_DEFENSE / YELLOW_SELECTIVE / GREEN_OFFENSE) 与动态路线门禁。
"""

from __future__ import annotations

import logging
import math
import os
import pickle
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("ats.regime_trap_evaluator")

# ---------------------------------------------------------------------------
# 路由中文映射（统一展示）
# ---------------------------------------------------------------------------
ROUTE_LABEL_CN: Dict[str, str] = {
    "ALERT": "普通预警",
    "MOMENTUM": "动能异动",
    "high_drop": "冲高回落",
    "master_momentum": "主力动能",
    "bear_trap_reversal": "陷阱反转",
    "top_signal": "顶部风险",
    "open_is_low": "开盘即低",
    "auction_high_open": "竞价高开",
    "bull_trap_exit": "诱多离场",
    "pullback_upper": "回踩上沿",
    "low_open_high_walk": "低开高走",
    "low_open_breakout": "低开突破",
    "BREAKOUT_STAR": "起跳新星",
    "TAIL_LURKING": "尾盘潜伏",
    "gap_up": "跳空高开",
    "AUCTION_SNIPER": "竞价狙击",
    "momentum_failure": "动能衰竭",
    "strong_auction_open": "强力竞价",
    "FIRST_OBSERVED_TREND": "热榜初现趋势",
    "FIRST_OBSERVED_BOTTOM": "热榜初现筑底",
    "OPEN_LOW_VWAP_CONFIRMED": "开盘即低VWAP确认",
    "PROMOTED_TO_CORE_LEADER": "晋级核心龙头",
    "REARMED": "结构重燃",
    "LEADER_SWITCH": "龙头切换",
    "TIDE_VANGUARD_LAUNCH": "潮汐先锋启动",
    "MINED_MA5_BREAKOUT_BUY": "MA5突破挖掘",
}


def route_label_cn(route_id: str) -> str:
    """将 route_id 或 signal_type 转为简短中文标签。"""
    rid = str(route_id or "").strip()
    if not rid:
        return "未知"
    sig = rid.split(":", 1)[-1].strip()
    return ROUTE_LABEL_CN.get(sig, ROUTE_LABEL_CN.get(rid, sig))


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _resolve_app_root(root_dir: Optional[str | Path] = None) -> Path:
    if root_dir:
        return Path(root_dir)
    if not _is_pytest():
        try:
            from sys_utils import get_app_root
            return Path(get_app_root())
        except Exception:
            pass
    try:
        from sys_utils import get_app_root
        return Path(get_app_root())
    except Exception:
        return Path(os.path.dirname(os.path.abspath(sys.executable)))


def _resolve_default_minute_cache() -> Optional[Path]:
    candidates: List[str] = []
    try:
        from JohnsonUtil import commonTips as cct
        ram_dir = cct.get_ramdisk_dir()
        if ram_dir:
            if len(ram_dir) == 2 and ram_dir.endswith(":"):
                ram_dir += os.sep
            candidates.append(os.path.join(ram_dir, "minute_kline_cache.pkl"))
    except Exception:
        pass
    try:
        from sys_utils import get_app_root, safe_resolve_path
        app_root = get_app_root()
        candidates.append(os.path.join(app_root, "minute_kline_cache.pkl"))
        candidates.append(safe_resolve_path(r"G:\minute_kline_cache.pkl"))
    except Exception:
        candidates.append(r"G:\minute_kline_cache.pkl")

    for c in candidates:
        try:
            p = Path(c)
            if p.is_file():
                return p
        except Exception:
            continue
    return None


def _norm_code6(raw: Any) -> str:
    s = str(raw or "").strip().split(".")[0]
    low = s.lower()
    if len(low) >= 8 and low[:2] in ("sh", "sz", "bj") and low[2:].isdigit():
        return low[2:].zfill(6)
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits.zfill(6) if digits else ""


def _limit_pct_for_code(code: str) -> float:
    c = _norm_code6(code)
    if c.startswith(("300", "301", "688", "689")):
        return 19.6
    if c.startswith(("43", "83", "87", "92")):
        return 29.6
    return 9.6


# ---------------------------------------------------------------------------
# 1. 分钟 K 线缓存只读加载（支持 Zstd + 标准 Pickle，带文件签名缓存）
# ---------------------------------------------------------------------------
_CACHE_LOCK = threading.Lock()
_MINUTE_OHLC_MEM_CACHE: Dict[str, Tuple[Tuple[float, int], Tuple[List[str], Dict[str, Tuple[List[str], Dict[str, Tuple[float, float, float, float]]]]]]] = {}


def load_minute_cache_daily_ohlc(
    cache_path: Optional[str | Path] = None,
) -> Tuple[List[str], Dict[str, Tuple[List[str], Dict[str, Tuple[float, float, float, float]]]]]:
    """只读加载分钟 K 线缓存并聚合成日级 OHLC。

    返回:
        (sorted_days, {code6: (sorted_code_days, {day: (open, high, low, close)})})
    """
    p: Optional[Path] = Path(cache_path) if cache_path else _resolve_default_minute_cache()
    if p is None or not p.is_file():
        return [], {}

    try:
        st = p.stat()
        sig = (float(st.st_mtime), int(st.st_size))
        key = str(p)
    except OSError:
        return [], {}

    with _CACHE_LOCK:
        hit = _MINUTE_OHLC_MEM_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]

    try:
        with open(p, "rb") as f:
            head = f.read(4)
            f.seek(0)
            if head == b"\x28\xb5\x2f\xfd":
                import zstandard as zstd
                dctx = zstd.ZstdDecompressor()
                with dctx.stream_reader(f) as reader:
                    raw = pickle.loads(reader.read())
            else:
                raw = pickle.load(f)
    except Exception as exc:
        logger.warning("[RegimeTrapEvaluator] 加载分钟缓存失败 (%s): %s", p, exc)
        return [], {}

    cache_map: Optional[Dict[Any, Any]] = None
    if isinstance(raw, dict):
        if isinstance(raw.get("data"), dict):
            cache_map = raw["data"]
        elif isinstance(raw.get("cache"), dict):
            cache_map = raw["cache"]
        else:
            # 可能是 {code: structured_array}
            cache_map = raw
    if not isinstance(cache_map, dict) or not cache_map:
        return [], {}

    day_ohlc: Dict[str, Tuple[List[str], Dict[str, Tuple[float, float, float, float]]]] = {}
    all_days: Set[str] = set()
    localtime = time.localtime
    strftime = time.strftime

    for raw_code, arr in cache_map.items():
        if arr is None or not hasattr(arr, "__len__"):
            continue
        try:
            n = len(arr)
            if n == 0:
                continue
            ts_arr = arr["time"]
            o_arr = arr["open"]
            h_arr = arr["high"]
            l_arr = arr["low"]
            c_arr = arr["close"]
        except Exception:
            continue

        code = _norm_code6(raw_code)
        if not code:
            continue

        dm: Dict[str, List[float]] = {}
        for ts_v, ov, hv, lv, cv in zip(ts_arr, o_arr, h_arr, l_arr, c_arr):
            try:
                cf = float(cv)
                if cf <= 0.0 or not math.isfinite(cf):
                    continue
                of = float(ov)
                hf = float(hv)
                lf = float(lv)
                ts_i = int(ts_v)
            except Exception:
                continue
            ds = strftime("%Y-%m-%d", localtime(ts_i))
            all_days.add(ds)
            prev = dm.get(ds)
            if prev is None:
                dm[ds] = [of if of > 0 else cf, hf if hf > 0 else cf, lf if lf > 0 else cf, cf]
            else:
                if hf > prev[1]:
                    prev[1] = hf
                if lf > 0.0 and (prev[2] <= 0.0 or lf < prev[2]):
                    prev[2] = lf
                prev[3] = cf

        if dm:
            dm_tuple = {d: (v[0], v[1], v[2], v[3]) for d, v in dm.items()}
            day_ohlc[code] = (sorted(dm_tuple.keys()), dm_tuple)

    sorted_days = sorted(all_days)
    result = (sorted_days, day_ohlc)
    with _CACHE_LOCK:
        _MINUTE_OHLC_MEM_CACHE[key] = (sig, result)
    return result


# ---------------------------------------------------------------------------
# 2. 生态与诱多杀跌评估器
# ---------------------------------------------------------------------------
class MarketRegimeTrapEvaluator:
    """市场生态红黄绿灯 + 全市场大涨次日杀跌率 + 近 10 日信号体检引擎。"""

    _instance: Optional["MarketRegimeTrapEvaluator"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "MarketRegimeTrapEvaluator":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(
        self,
        *,
        root_dir: Optional[str | Path] = None,
        market_pulse_db: Optional[str | Path] = None,
        signal_strategy_db: Optional[str | Path] = None,
        unified_ledger_db: Optional[str | Path] = None,
        minute_cache_path: Optional[str | Path] = None,
        lookback_days: int = 10,
    ):
        self._lock = threading.RLock()
        self.root_dir = _resolve_app_root(root_dir)
        self.market_pulse_db = Path(market_pulse_db) if market_pulse_db else (self.root_dir / "market_pulse.db")
        self.signal_strategy_db = Path(signal_strategy_db) if signal_strategy_db else (self.root_dir / "signal_strategy.db")
        self.unified_ledger_db = (
            Path(unified_ledger_db)
            if unified_ledger_db
            else (self.root_dir / "logs" / "signal_tracking" / "unified_ledger.db")
        )
        self.minute_cache_path = Path(minute_cache_path) if minute_cache_path else None
        self.lookback_days = max(3, int(lookback_days))
        self._last_snapshot: Optional[Dict[str, Any]] = None
        self._last_refresh_ts: float = 0.0

    def get_cached_snapshot(
        self,
        max_age_sec: float = 60.0,
        live_df: Any = None,
    ) -> Dict[str, Any]:
        """获取缓存的生态体检快照；超期则刷新。"""
        now_ts = time.time()
        with self._lock:
            if self._last_snapshot is not None and (now_ts - self._last_refresh_ts) < max(0.0, float(max_age_sec)):
                return dict(self._last_snapshot)
        return self.refresh(live_df=live_df)

    def refresh(self, live_df: Any = None) -> Dict[str, Any]:
        """执行完整只读体检并更新缓存快照。"""
        warnings: List[str] = []
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today_s = datetime.now().strftime("%Y-%m-%d")

        # 1. 读取 market_pulse.db 近 15 日广度与情绪状态
        breadth_history = self._load_breadth_history(warnings)

        # 2. 如果传入实时 live_df，重算当日广度并覆盖盘初静态误判（如 REPAIR）
        live_breadth = self._compute_live_breadth(live_df)
        if live_breadth is not None:
            b_day = live_breadth.get("date") or today_s
            merged = False
            for i, row in enumerate(breadth_history):
                if row.get("date") == b_day:
                    breadth_history[i] = {**row, **live_breadth, "source": "live_df"}
                    merged = True
                    break
            if not merged:
                breadth_history.insert(0, {**live_breadth, "source": "live_df"})
                breadth_history.sort(key=lambda r: str(r.get("date") or ""), reverse=True)

        # 当日摘要与连续普跌天数
        latest_breadth = breadth_history[0] if breadth_history else {
            "date": today_s,
            "up_count": 0,
            "down_count": 0,
            "limit_up": 0,
            "limit_down": 0,
            "temperature": 50.0,
            "index_pct": 0.0,
            "db_state": "UNKNOWN",
            "source": "missing",
        }
        consecutive_down_days = self._count_consecutive_down_days(breadth_history)

        # 修正 db_state 误判标记
        raw_db_state = str(latest_breadth.get("db_state") or "UNKNOWN")
        temp_val = float(latest_breadth.get("temperature") or 0.0)
        down_cnt = int(latest_breadth.get("down_count") or 0)
        up_cnt = int(latest_breadth.get("up_count") or 0)
        state_overridden = False
        effective_state = raw_db_state
        if (down_cnt >= 3500 or (up_cnt + down_cnt >= 1000 and temp_val < 25.0)) and raw_db_state in ("REPAIR", "NEUTRAL", "REVERSAL", "BULL", "FOMO"):
            effective_state = "PANIC"
            state_overridden = True

        # 3. 加载分钟 K 线缓存并计算全市场大涨股次日杀跌统计
        sorted_days, day_ohlc = load_minute_cache_daily_ohlc(self.minute_cache_path)
        if not sorted_days:
            warnings.append("minute_cache_unavailable")

        big_gain_daily, recent3_stats = self._compute_big_gain_next_day_stats(sorted_days, day_ohlc)

        # 4. 近 lookback_days 日全系统信号归集体检
        route_stats = self._compute_signal_route_stats(sorted_days, day_ohlc, warnings)
        trap_routes: Set[str] = {r["route_id"] for r in route_stats if r.get("auto_gate") == "BLOCK_TRAP"}
        trap_signal_types: Set[str] = {
            r["route_id"].split(":", 1)[-1] for r in route_stats if r.get("auto_gate") == "BLOCK_TRAP"
        }
        allow_routes: Set[str] = {r["route_id"] for r in route_stats if r.get("auto_gate") == "ALLOW"}

        # 5. 计算三态生态灯
        r3_kill3 = float(recent3_stats.get("kill3_rate", 0.0))
        r3_gap_dn = float(recent3_stats.get("gap_down_rate", 0.0))
        r3_t1_cl = float(recent3_stats.get("avg_t1_close", 0.0))

        reasons: List[str] = []
        if breadth_history:
            if temp_val < 25.0:
                reasons.append(f"温度冰点({temp_val:.1f})")
            if down_cnt >= 3500:
                reasons.append(f"普跌({down_cnt}只跌)")
            if consecutive_down_days >= 2:
                reasons.append(f"连续{consecutive_down_days}日普跌")
        if r3_kill3 >= 0.30:
            reasons.append(f"近3日大涨次日杀跌{r3_kill3*100:.1f}%")
        elif r3_kill3 >= 0.20:
            reasons.append(f"近3日大涨次日杀跌偏高({r3_kill3*100:.1f}%)")

        if (
            (breadth_history and (temp_val < 25.0 or down_cnt >= 3500))
            or consecutive_down_days >= 2
            or r3_kill3 >= 0.30
        ):
            regime_light = "RED_DEFENSE"
            regime_label = "🔴 主杀/诱多防御期"
            suppress_chase_voice = True
            action_guidance = "连续普跌/诱多主杀红灯：冻结追涨突破，仅保留持仓风控与尾盘潜伏/极少数强承接低吸"
        elif (breadth_history and temp_val < 50.0) or r3_kill3 >= 0.20:
            regime_light = "YELLOW_SELECTIVE"
            regime_label = "🟡 分化精选期"
            suppress_chase_voice = False
            action_guidance = "分化震荡黄灯：谨慎控制仓位，仅放行近10日正期望路线与低吸承接"
        else:
            regime_light = "GREEN_OFFENSE"
            regime_label = "🟢 主升赚钱效应期"
            suppress_chase_voice = False
            action_guidance = "广度健康且次日溢价良性：可按主线共振与梯度机会正常筛选"

        snapshot: Dict[str, Any] = {
            "updated_at": now_str,
            "trade_date": str(latest_breadth.get("date") or today_s),
            "regime_light": regime_light,
            "regime_label": regime_label,
            "regime_reasons": reasons,
            "suppress_chase_voice": suppress_chase_voice,
            "action_guidance": action_guidance,
            "effective_state": effective_state,
            "raw_db_state": raw_db_state,
            "state_overridden": state_overridden,
            "up_count": up_cnt,
            "down_count": down_cnt,
            "limit_up": int(latest_breadth.get("limit_up") or 0),
            "limit_down": int(latest_breadth.get("limit_down") or 0),
            "temperature": round(temp_val, 1),
            "index_pct": round(float(latest_breadth.get("index_pct") or 0.0), 2),
            "consecutive_down_days": consecutive_down_days,
            "breadth_source": str(latest_breadth.get("source") or "db"),
            "breadth_history": breadth_history[:12],
            "big_gain_daily": big_gain_daily,
            "recent3_big_gain": {
                "sample_count": int(recent3_stats.get("sample_count", 0)),
                "gap_down_rate": round(r3_gap_dn, 4),
                "kill3_rate": round(r3_kill3, 4),
                "red_rate": round(float(recent3_stats.get("red_rate", 0.0)), 4),
                "avg_t1_open": round(float(recent3_stats.get("avg_t1_open", 0.0)), 2),
                "avg_t1_close": round(r3_t1_cl, 2),
            },
            "route_stats": route_stats,
            "trap_routes": sorted(trap_routes),
            "trap_signal_types": sorted(trap_signal_types),
            "allow_routes": sorted(allow_routes),
            "minute_cache_days": sorted_days,
            "warnings": warnings,
        }
        with self._lock:
            self._last_snapshot = snapshot
            self._last_refresh_ts = time.time()
        return dict(snapshot)

    def _load_breadth_history(self, warnings: List[str]) -> List[Dict[str, Any]]:
        if not self.market_pulse_db.is_file():
            warnings.append("market_pulse_db_missing")
            return []
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{self.market_pulse_db}?mode=ro", uri=True, timeout=2.0)
            rows = conn.execute(
                """
                SELECT s.date, s.up_count, s.down_count, s.limit_up, s.limit_down,
                       s.temperature, s.index_pct, st.state
                FROM daily_sentiment s
                LEFT JOIN current_sentiment_state st ON s.date = st.session_date
                ORDER BY s.date DESC
                LIMIT 15
                """
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                out.append({
                    "date": str(r[0] or ""),
                    "up_count": int(r[1] or 0),
                    "down_count": int(r[2] or 0),
                    "limit_up": int(r[3] or 0),
                    "limit_down": int(r[4] or 0),
                    "temperature": float(r[5] or 0.0),
                    "index_pct": float(r[6] or 0.0),
                    "db_state": str(r[7] or "UNKNOWN"),
                    "source": "market_pulse.db",
                })
            return out
        except Exception as exc:
            logger.debug("[RegimeTrapEvaluator] 读取 market_pulse.db 异常: %s", exc)
            warnings.append(f"market_pulse_read_err:{exc}")
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    @staticmethod
    def _compute_live_breadth(live_df: Any) -> Optional[Dict[str, Any]]:
        if live_df is None or getattr(live_df, "empty", True):
            return None
        try:
            cols = list(getattr(live_df, "columns", ()))
            pct_col = next((c for c in ("percent", "pct", "change_pct", "chg", "day_pct") if c in cols), None)
            if pct_col is None:
                return None

            up_cnt = 0
            dn_cnt = 0
            lu_cnt = 0
            ld_cnt = 0
            total = 0

            # 快速列数组提取
            pct_vals = live_df[pct_col].tolist()
            if "code" in cols:
                code_vals = live_df["code"].tolist()
            else:
                code_vals = list(live_df.index)

            for raw_c, raw_p in zip(code_vals, pct_vals):
                try:
                    p = float(raw_p)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(p):
                    continue
                c = _norm_code6(raw_c)
                if not c or c in ("999999", "000001", "399001", "399006") and str(raw_c).lower().startswith(("sh", "sz")):
                    continue
                total += 1
                if p > 0.0:
                    up_cnt += 1
                elif p < 0.0:
                    dn_cnt += 1
                lim = _limit_pct_for_code(c)
                if p >= lim:
                    lu_cnt += 1
                elif p <= -lim:
                    ld_cnt += 1

            if total < 50:
                return None

            temp = round((up_cnt / max(1, up_cnt + dn_cnt)) * 100.0, 1)
            trade_date = datetime.now().strftime("%Y-%m-%d")
            if "trade_date" in cols:
                try:
                    td_val = str(live_df["trade_date"].iloc[0] or "").strip()[:10]
                    if len(td_val) == 10 and td_val[4] == "-":
                        trade_date = td_val
                except Exception:
                    pass
            return {
                "date": trade_date,
                "up_count": up_cnt,
                "down_count": dn_cnt,
                "limit_up": lu_cnt,
                "limit_down": ld_cnt,
                "temperature": temp,
            }
        except Exception as exc:
            logger.debug("[RegimeTrapEvaluator] 实时广度计算跳过: %s", exc)
            return None

    @staticmethod
    def _count_consecutive_down_days(history: List[Dict[str, Any]]) -> int:
        cnt = 0
        for row in history:
            up_c = int(row.get("up_count") or 0)
            dn_c = int(row.get("down_count") or 0)
            if dn_c >= 3000 or (up_c > 0 and dn_c > up_c * 1.6):
                cnt += 1
            else:
                break
        return cnt

    def _compute_big_gain_next_day_stats(
        self,
        sorted_days: List[str],
        day_ohlc: Dict[str, Tuple[List[str], Dict[str, Tuple[float, float, float, float]]]],
    ) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
        if len(sorted_days) < 3 or not day_ohlc:
            return [], {
                "sample_count": 0,
                "gap_down_rate": 0.0,
                "kill3_rate": 0.0,
                "red_rate": 0.0,
                "avg_t1_open": 0.0,
                "avg_t1_close": 0.0,
            }

        daily: List[Dict[str, Any]] = []
        start_i = max(1, len(sorted_days) - self.lookback_days)
        for i in range(start_i, len(sorted_days) - 1):
            d_prev, d0, d1 = sorted_days[i - 1], sorted_days[i], sorted_days[i + 1]
            gaps: List[float] = []
            cls: List[float] = []
            gap_dn = 0
            kill3 = 0
            red = 0
            for _code, (_ds, dm) in day_ohlc.items():
                p_bar = dm.get(d_prev)
                c_bar = dm.get(d0)
                n_bar = dm.get(d1)
                if p_bar is None or c_bar is None or n_bar is None:
                    continue
                prev_c = p_bar[3]
                c0 = c_bar[3]
                o1, _h1, _l1, c1 = n_bar
                if prev_c <= 0.0 or c0 <= 0.0:
                    continue
                if (c0 / prev_c - 1.0) * 100.0 >= 5.0:
                    gap = (o1 / c0 - 1.0) * 100.0
                    cl1 = (c1 / c0 - 1.0) * 100.0
                    gaps.append(gap)
                    cls.append(cl1)
                    if gap < -0.5:
                        gap_dn += 1
                    if cl1 <= -3.0:
                        kill3 += 1
                    if cl1 > 0.0:
                        red += 1
            if gaps:
                n = len(gaps)
                daily.append({
                    "date": d0,
                    "next_date": d1,
                    "count": n,
                    "gap_dn_cnt": gap_dn,
                    "kill3_cnt": kill3,
                    "red_cnt": red,
                    "gap_down_rate": round(gap_dn / n, 4),
                    "kill3_rate": round(kill3 / n, 4),
                    "red_rate": round(red / n, 4),
                    "avg_t1_open": round(sum(gaps) / n, 2),
                    "avg_t1_close": round(sum(cls) / n, 2),
                })

        # 汇总最近 3 个已结算交易日
        recent3 = daily[-3:]
        tot_n = sum(x["count"] for x in recent3)
        if tot_n <= 0:
            return daily, {
                "sample_count": 0,
                "gap_down_rate": 0.0,
                "kill3_rate": 0.0,
                "red_rate": 0.0,
                "avg_t1_open": 0.0,
                "avg_t1_close": 0.0,
            }
        tot_gd = sum(x["gap_dn_cnt"] for x in recent3)
        tot_k3 = sum(x["kill3_cnt"] for x in recent3)
        tot_red = sum(x["red_cnt"] for x in recent3)
        w_open = sum(x["avg_t1_open"] * x["count"] for x in recent3) / tot_n
        w_close = sum(x["avg_t1_close"] * x["count"] for x in recent3) / tot_n
        return daily, {
            "sample_count": tot_n,
            "gap_down_rate": tot_gd / tot_n,
            "kill3_rate": tot_k3 / tot_n,
            "red_rate": tot_red / tot_n,
            "avg_t1_open": w_open,
            "avg_t1_close": w_close,
        }

    def _compute_signal_route_stats(
        self,
        sorted_days: List[str],
        day_ohlc: Dict[str, Tuple[List[str], Dict[str, Tuple[float, float, float, float]]]],
        warnings: List[str],
    ) -> List[Dict[str, Any]]:
        if len(sorted_days) < 2 or not day_ohlc:
            return []
        start_day = sorted_days[max(0, len(sorted_days) - self.lookback_days)]
        end_day = sorted_days[-1]

        # 去重集合: (day, code6, route_id)
        seen_keys: Set[Tuple[str, str, str]] = set()

        # 来源 1: signal_strategy.db (signal_message)
        if self.signal_strategy_db.is_file():
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = sqlite3.connect(f"file:{self.signal_strategy_db}?mode=ro", uri=True, timeout=3.0)
                rows = conn.execute(
                    """
                    SELECT created_date, code, signal_type, source
                    FROM signal_message
                    WHERE created_date >= ? AND created_date < ?
                    GROUP BY created_date, code, signal_type, source
                    """,
                    (start_day, end_day),
                ).fetchall()
                for d, code, stype, src in rows:
                    c = _norm_code6(code)
                    ds = str(d or "")[:10]
                    st = str(stype or "").strip()
                    sr = str(src or "live_strategy").strip()
                    if ds and c and st:
                        seen_keys.add((ds, c, f"{sr}:{st}"))
            except Exception as exc:
                logger.debug("[RegimeTrapEvaluator] 读取 signal_strategy.db 异常: %s", exc)
                warnings.append(f"signal_db_err:{exc}")
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        # 来源 2: unified_ledger.db (events)
        if self.unified_ledger_db.is_file():
            conn2: Optional[sqlite3.Connection] = None
            try:
                conn2 = sqlite3.connect(f"file:{self.unified_ledger_db}?mode=ro", uri=True, timeout=2.0)
                rows2 = conn2.execute(
                    """
                    SELECT trade_date, code, route_id
                    FROM events
                    WHERE trade_date >= ? AND trade_date < ?
                    GROUP BY trade_date, code, route_id
                    """,
                    (start_day, end_day),
                ).fetchall()
                for d, code, rid in rows2:
                    c = _norm_code6(code)
                    ds = str(d or "")[:10]
                    r = str(rid or "").strip()
                    if ds and c and r:
                        seen_keys.add((ds, c, r))
            except Exception as exc:
                logger.debug("[RegimeTrapEvaluator] 读取 unified_ledger.db 异常: %s", exc)
            finally:
                if conn2 is not None:
                    try:
                        conn2.close()
                    except Exception:
                        pass

        if not seen_keys:
            return []

        buckets: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {
                "n": 0,
                "gap_dn": 0,
                "kill3": 0,
                "trap": 0,
                "red": 0,
                "t1_o": [],
                "t1_h": [],
                "t1_c": [],
                "t3_c": [],
            }
        )

        for d, c, rid in seen_keys:
            ent = day_ohlc.get(c)
            if ent is None:
                continue
            ds_list, dm = ent
            if d not in dm:
                continue
            idx = ds_list.index(d)
            if idx + 1 >= len(ds_list):
                continue
            c0 = dm[d][3]
            if c0 <= 0.0:
                continue
            o1, h1, _l1, c1 = dm[ds_list[idx + 1]]
            gap = (o1 / c0 - 1.0) * 100.0
            hi1 = (h1 / c0 - 1.0) * 100.0
            cl1 = (c1 / c0 - 1.0) * 100.0

            b = buckets[rid]
            b["n"] += 1
            if gap < -0.5:
                b["gap_dn"] += 1
            if cl1 <= -3.0:
                b["kill3"] += 1
            if (gap >= 0.5 or hi1 >= 2.0) and cl1 <= -1.0:
                b["trap"] += 1
            if cl1 > 0.0:
                b["red"] += 1
            b["t1_o"].append(gap)
            b["t1_h"].append(hi1)
            b["t1_c"].append(cl1)
            if idx + 3 < len(ds_list):
                c3 = dm[ds_list[idx + 3]][3]
                b["t3_c"].append((c3 / c0 - 1.0) * 100.0)

        out: List[Dict[str, Any]] = []
        for rid, b in buckets.items():
            n = int(b["n"])
            if n <= 0:
                continue
            gd_r = b["gap_dn"] / n
            k3_r = b["kill3"] / n
            tr_r = b["trap"] / n
            win_r = b["red"] / n
            avg_o = sum(b["t1_o"]) / n
            avg_h = sum(b["t1_h"]) / n
            avg_c = sum(b["t1_c"]) / n
            avg_t3 = (sum(b["t3_c"]) / len(b["t3_c"])) if b["t3_c"] else None

            if n >= 5:
                if avg_c <= -1.0 or k3_r >= 0.30 or tr_r >= 0.30:
                    auto_gate = "BLOCK_TRAP"
                elif avg_c >= 0.2 and k3_r <= 0.15 and win_r >= 0.45:
                    auto_gate = "ALLOW"
                else:
                    auto_gate = "DOWNWEIGHT"
            else:
                auto_gate = "DOWNWEIGHT"

            out.append({
                "route_id": rid,
                "label_cn": route_label_cn(rid),
                "sample_count": n,
                "gap_down_rate": round(gd_r, 4),
                "kill3_rate": round(k3_r, 4),
                "bull_trap_rate": round(tr_r, 4),
                "win_rate": round(win_r, 4),
                "avg_t1_open": round(avg_o, 2),
                "avg_t1_high": round(avg_h, 2),
                "avg_t1_close": round(avg_c, 2),
                "avg_t3_close": round(avg_t3, 2) if avg_t3 is not None else None,
                "auto_gate": auto_gate,
            })

        out.sort(key=lambda x: (-x["sample_count"], -x["avg_t1_close"]))
        return out
