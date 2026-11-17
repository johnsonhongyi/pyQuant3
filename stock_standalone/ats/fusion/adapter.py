# -*- coding: utf-8 -*-
"""ats/fusion/adapter.py — 把现有实时行/快照适配成 SignalEvent。

为什么单独一层：
    `stock_live_strategy._detect_signals_single_stock` 拿到的 `row` 是
    `convert_quotes_to_df` 产出的 DataFrame 行，`snap` 是稀疏的监控快照，
    两者的字段随数据源、resample、是否 alpha 行情而不同。
    适配层负责"尽力取值 + 缺省不崩"，绝不让融合层反向依赖业务对象。

字段优先级：row（实时行情） > snap（监控快照） > 计算回退 > 中性默认。
所有缺失都退化为中性值并在 `extra['missing']` 里记账，便于影子期统计覆盖率。
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ats.fusion.contract import SignalEvent

_NEUTRAL = {
    "taker_buy_ratio": 50.0,
    "bid_pressure": 50.0,
    "slope_score": 40.0,
    "intent_score": 50.0,
    "structure_clarity": 0.0,
}


def _num(value: Any, default: float = 0.0) -> float:
    """把 None / NaN / pd.NA / '-' / '12.3%' 统一成 float。"""
    if value is None:
        return default
    try:
        if isinstance(value, str):
            s = value.strip().replace("%", "").replace(",", "")
            if not s or s in ("-", "--", "nan", "None", "NaN"):
                return default
            return float(s)
        f = float(value)
    except Exception:
        return default
    if math.isnan(f) or math.isinf(f):
        return default
    return f


def _get(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    try:
        return obj.get(key)
    except Exception:
        return None


def _first_num(sources: List[Tuple[Any, str]], default: float = 0.0) -> float:
    for obj, key in sources:
        v = _num(_get(obj, key), float("nan"))
        if v == v and v != 0.0:
            return v
    return default


def _first_raw(sources: List[Tuple[Any, str]]) -> Any:
    for obj, key in sources:
        v = _get(obj, key)
        if v is not None and v != "":
            return v
    return None


def _quote_tick_timestamp(quote: Any, day: str) -> float:
    """展示证据优先使用交易所时刻，不用缓存写入时间刷新旧报价。"""
    for key in ("ticktime", "server_ts", "ts", "timestamp", "time"):
        value = _get(quote, key)
        if value is None:
            if key == "ticktime":
                try:
                    if key in quote:
                        return 0.0
                except (TypeError, AttributeError):
                    return 0.0
            continue
        raw = str(value).strip()
        if raw.lower() in ("", "none", "nan", "nat", "<na>"):
            if key == "ticktime":
                return 0.0
            continue
        if key != "ticktime" and _get(quote, "quote_timestamp_verified") is not True:
            return 0.0  # 仅凭接收或缓存时间不能证明报价时间。
        try:
            if hasattr(value, "to_pydatetime"):
                ts = float(value.to_pydatetime().timestamp())
            elif hasattr(value, "timestamp"):
                ts = float(value.timestamp())
            else:
                try:
                    ts = float(raw)
                    if ts > 1e12:
                        ts /= 1000.0
                except ValueError:
                    text = f"{day} {raw}" if len(raw) <= 8 and ":" in raw else raw
                    try:
                        parsed = datetime.fromisoformat(text)
                    except ValueError:
                        parsed = None
                        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                            try:
                                parsed = datetime.strptime(text, fmt)
                                break
                            except ValueError:
                                continue
                        if parsed is None:
                            raise ValueError("unparseable quote timestamp")
                    ts = parsed.timestamp()
            if math.isfinite(ts) and ts > 1e9:
                return ts
        except (TypeError, ValueError, OverflowError, OSError):
            pass
        return 0.0  # 明确存在但无效的高优先级时间不得回退到其他时间。
    return 0.0


def _display_vwap_from_quote(quote: Any, low: float, high: float, now: float, day: str) -> Tuple[float, str]:
    """只接受同一报价行中可核验的均价，不使用现价或昨日值兜底。"""
    declared = str(_get(quote, "vwap_source")).strip().lower()
    if declared not in ("", "none", "nan", "<na>", "explicit", "vwap", "nclose", "amount_vol", "amount_vol_shares", "amount_vol_lots"):
        return 0.0, "unavailable"
    value = _num(_get(quote, "vwap"))
    if value > 0:
        return (value, "vwap") if math.isfinite(value) and low <= value <= high else (0.0, "unavailable")
    nclose = _num(_get(quote, "nclose"))
    if nclose > 0 and (not math.isfinite(nclose) or not low <= nclose <= high):
        return 0.0, "unavailable"
    amount = _num(_get(quote, "amount"))
    volume = _num(_get(quote, "vol"))
    unit = str(_get(quote, "vol_unit")).strip().lower()
    if unit not in ("", "none", "nan", "<na>", "shares", "lots"):
        return 0.0, "unavailable"
    factors = (1.0,) if unit == "shares" else (100.0,) if unit == "lots" else (1.0, 100.0)
    candidates = []
    if math.isfinite(amount) and math.isfinite(volume) and amount > 0 and volume > 0:
        candidates = [(amount / (volume * factor), factor) for factor in factors]
        candidates = [(value, factor) for value, factor in candidates if math.isfinite(value) and low <= value <= high]
    if len(candidates) == 1:
        value, factor = candidates[0]
        if nclose > 0 and abs(nclose - value) <= 0.011:
            return nclose, "nclose_amount_vol"
        return value, "amount_vol_shares" if factor == 1.0 else "amount_vol_lots"
    if len(candidates) > 1:
        return 0.0, "unavailable"
    if amount > 0 and volume > 0:
        return 0.0, "unavailable"  # 存在量额但无法解释其单位或价格范围。
    source = str(_get(quote, "nclose_source")).strip().lower()
    nclose_ts = _quote_tick_timestamp({"ticktime": _get(quote, "nclose_ts")}, day)
    if (nclose > 0 and source in ("intraday_vwap", "amount_vol") and nclose_ts > 0
            and 0 <= now - nclose_ts <= 20.0 and today_str(nclose_ts) == day):
        return nclose, "nclose_verified"
    return 0.0, "unavailable"


def today_str(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts else time.time()))


# A 股连续竞价 + 集合竞价的可评估窗口（与监控侧口径一致）
TRADING_SESSION = ("09:15", "15:05")


def in_trading_session(ts: Optional[float] = None) -> bool:
    """是否落在当日交易时段（09:15~15:05）。"""
    try:
        hm = time.strftime("%H:%M", time.localtime(float(ts) if ts else time.time()))
    except Exception:
        return False
    return TRADING_SESSION[0] <= hm <= TRADING_SESSION[1]


def is_today(ts: Optional[float] = None) -> bool:
    """时间戳是否属于今天。"""
    try:
        return today_str(ts) == today_str()
    except Exception:
        return False


def is_data_hygiene_ok(
    event: SignalEvent,
    expected_day: str = "",
    stale_seconds: float = 20.0,
    require_verified_source: bool = False,
) -> Tuple[bool, str]:
    """前置数据卫生门禁。

    返回 (is_ok, reason)。若不通过，reason 描述具体原因。
    """
    if event.price <= 0:
        return False, "行情缺失(现价无效<=0)"
    if event.vwap <= 0:
        return False, "行情缺失(分时均价无效<=0)"
    missing = event.extra.get("missing") or []
    if "pct" in missing:
        return False, "行情缺失(涨跌幅与昨收无效)"
    if event.freshness_s > stale_seconds:
        return False, f"数据过期({event.freshness_s:.1f}s > {stale_seconds}s)"
    exp_day = expected_day or today_str(event.ts if event.ts > 0 else time.time())
    if exp_day and event.trade_date and event.trade_date != exp_day:
        return False, f"跨交易日数据({event.trade_date} != {exp_day})"
    if require_verified_source:
        if event.extra.get("freshness_unverified"):
            return False, "未验证的时间戳来源"
        if event.extra.get("trade_date_unverified"):
            return False, "未验证的交易日来源"
    return True, ""


class LaunchTracker:
    """记录每个标的"本轮启动"的时刻，用于先手衰减。

    判定启动：当日涨幅 >= 1.0% 或 现价站上分时均价 0.5% 以上。
    这是近似口径——现有各引擎没有统一的 launch_ts，等 P2 接入
    `signal_timeline` 的首个 TRIGGERED bar 后应替换为精确值。
    单日重置，容量上限 6000，超限淘汰最早记录。
    """

    def __init__(self, pct_threshold: float = 1.0, bias_threshold: float = 0.5, capacity: int = 6000):
        self._lock = threading.Lock()
        self._day = ""
        self._marks: Dict[str, float] = {}
        self._pct_threshold = pct_threshold
        self._bias_threshold = bias_threshold
        self._capacity = capacity

    def note(
        self,
        code: str,
        ts: float,
        pct: float,
        price: float,
        vwap: float,
        reset_wave: bool = False,
    ) -> float:
        day = today_str(ts)
        with self._lock:
            if day != self._day:
                self._day = day
                self._marks.clear()

            if reset_wave:
                wave_ts = max(0.0, float(ts) - 300.0)
                self._marks[code] = wave_ts
                return wave_ts

            marked = self._marks.get(code)
            if marked:
                return marked

            bias = ((price - vwap) / vwap * 100.0) if vwap > 0 else 0.0
            if pct >= self._pct_threshold or bias >= self._bias_threshold:
                if len(self._marks) >= self._capacity:
                    self._marks.pop(next(iter(self._marks)), None)
                self._marks[code] = float(ts)
                return float(ts)
            return 0.0

    def reset_code(self, code: str, ts: float) -> float:
        with self._lock:
            self._marks[code] = float(ts)
            return float(ts)

    def reset(self) -> None:
        with self._lock:
            self._marks.clear()
            self._day = ""


def build_event(
    row: Any,
    snap: Any = None,
    code: str = "",
    source: str = "live_strategy",
    now: Optional[float] = None,
    launch_ts: float = 0.0,
    trade_date: str = "",
) -> SignalEvent:
    """从实时行 + 快照构造 SignalEvent。永不抛异常。"""
    now = float(now if now is not None else time.time())
    missing: List[str] = []

    quote = row if _first_num([(row, "trade"), (row, "price"), (row, "close")]) > 0 else snap
    price = _first_num([(quote, "trade"), (quote, "price"), (quote, "close")])
    vwap = _first_num([(row, "vwap"), (snap, "vwap")])
    vwap_source = "explicit" if vwap > 0 else "unavailable"
    if vwap <= 0:
        amount = _first_num([(row, "amount"), (snap, "amount")])
        volume = _first_num([(row, "volume"), (row, "vol"), (snap, "volume")])
        if amount > 0 and volume > 0:
            vwap = amount / (volume * 100.0)
            vwap_source = "amount_vol"
    if vwap <= 0:
        missing.append("vwap")

    raw_pct = _num(_first_raw([(quote, "percent"), (quote, "change_pct"), (quote, "pct")]), float("nan"))
    prev_close = _first_num([(quote, "lastp1d"), (quote, "pre_close"), (quote, "prev_close"), (quote, "last_close")])
    if price > 0 and prev_close > 0:
        pct = (price / prev_close - 1.0) * 100.0
        pct_source = "price_prev_close"
    elif raw_pct == raw_pct:
        pct = raw_pct
        pct_source = "reported"
    else:
        pct = 0.0
        pct_source = "missing"
        missing.append("pct")
    day_open = _first_num([(row, "open"), (row, "open_price"), (snap, "open"), (snap, "open_price")], 0.0)
    day_high = _first_num([(row, "high"), (row, "high_price"), (snap, "high_price")])
    day_low = _first_num([(row, "low"), (row, "low_price"), (snap, "low_price")])
    amount = _first_num([(row, "amount"), (snap, "amount")])
    amount_wan = amount / 10000.0 if amount > 0 else _first_num([(snap, "amount_wan")])

    resistance = _first_num(
        [
            (snap, "resistance"),
            (snap, "neck_price"),
            (row, "neck_price"),
            (row, "yesterday_high"),
            (row, "last_high"),
            (row, "high_1d"),
        ]
    )
    base_support = _first_num(
        [
            (snap, "base_support"),
            (snap, "sbc_supp_price"),
            (row, "base_support"),
            (row, "sbc_supp_price"),
        ]
    )

    taker = _first_num([(snap, "taker_buy_ratio"), (row, "taker_buy_ratio")], float("nan"))
    bid_p = _first_num([(snap, "bid_pressure"), (row, "bid_pressure")], float("nan"))
    if taker != taker or bid_p != bid_p:
        try:
            from ats.fusion.enrich import depth_fields

            df_fb = depth_fields(snap, row=row)
            if taker != taker and "taker_buy_ratio" in df_fb:
                taker = float(df_fb["taker_buy_ratio"])
            if bid_p != bid_p and "bid_pressure" in df_fb:
                bid_p = float(df_fb["bid_pressure"])
        except Exception:
            pass

    if taker != taker:
        taker = _NEUTRAL["taker_buy_ratio"]
        missing.append("taker_buy_ratio")

    if bid_p != bid_p:
        bid_p = _NEUTRAL["bid_pressure"]
        missing.append("bid_pressure")

    slope = _first_num([(snap, "slope_score"), (row, "slope_score")], 0.0)
    if slope <= 0:
        slope = _NEUTRAL["slope_score"]
        missing.append("slope_score")

    intent = _first_num([(snap, "intent_score"), (row, "intent_score")], 0.0)
    if intent <= 0:
        intent = _NEUTRAL["intent_score"]
        missing.append("intent_score")

    clarity = _first_num(
        [(snap, "structure_clarity_score"), (snap, "structure_clarity"), (row, "structure_clarity")]
    )
    if clarity <= 0:
        missing.append("structure_clarity")

    # ---- 时间戳来源检测 ----
    ts_source = "unverified"
    freshness_unverified = False
    explicit_fresh = _first_raw([(snap, "freshness_s"), (row, "freshness_s")])
    freshness = 0.0
    if explicit_fresh is not None and str(explicit_fresh).strip() not in ("", "None", "nan"):
        freshness = _num(explicit_fresh, 0.0)
        ts_source = "explicit_freshness"
    else:
        src_ts = _first_num([(snap, "server_ts"), (row, "server_ts")])
        if src_ts > 1e9:
            freshness = max(0.0, now - src_ts)
            ts_source = "quote_server_ts"
        else:
            snap_ts = _first_num([(snap, "ts"), (snap, "timestamp")])
            if snap_ts > 1e9:
                freshness = max(0.0, now - snap_ts)
                ts_source = "snap_ts"
            else:
                row_ts = _first_num([(row, "ts"), (row, "time"), (row, "timestamp")])
                if row_ts > 1e9:
                    freshness = max(0.0, now - row_ts)
                    ts_source = "row_ts"
                elif _get(row, "bar_time") or _get(snap, "bar_time") or _get(row, "replay_bar") or _get(snap, "replay_bar"):
                    freshness = 0.0
                    ts_source = "replay_bar"
                else:
                    freshness = 0.0
                    ts_source = "unverified"
                    freshness_unverified = True

    is_leader = (
        bool(_get(snap, "is_leader"))
        or bool(_get(row, "is_leader"))
        or str(_get(snap, "global_fleet_role") or "") == "LEADER"
    )

    # 相对强度（5 日超额）：只有真实算出 rs5 时才置 has_rs，否则计入 missing，
    # 让覆盖率如实反映"这一轴没有数据"，不按 0 分拉低总分。
    rs5 = _first_num([(snap, "rs5"), (row, "rs5")], 0.0)
    has_rs = bool(_get(snap, "has_rs")) or bool(_get(row, "has_rs"))
    mkt_ret5 = _first_num([(snap, "mkt_ret5"), (row, "mkt_ret5")], 0.0)
    if not has_rs:
        missing.append("rs5")

    ma5 = _first_num([(row, "ma5d"), (row, "ma5"), (snap, "ma5d"), (snap, "ma5")])
    ma10 = _first_num([(row, "ma10d"), (row, "ma10"), (snap, "ma10d"), (snap, "ma10")])
    ma20 = _first_num([(row, "ma20d"), (row, "ma20"), (snap, "ma20d"), (snap, "ma20")])
    vwap_10d = _first_num(
        [
            (row, "ma10dcum"),
            (row, "vwap_10d"),
            (row, "vwap10"),
            (snap, "ma10dcum"),
            (snap, "vwap_10d"),
            (snap, "vwap10"),
        ]
    )
    ret5d = _first_num([(row, "per5d"), (row, "ret5d"), (snap, "ret5d"), (snap, "per5d")])
    ret10d = _first_num([(row, "per10d"), (row, "ret10d"), (snap, "ret10d")])
    ret20d = _first_num([(row, "per20d"), (row, "ret20d"), (snap, "ret20d")])
    days_since_high = _first_num([(row, "days_since_high"), (snap, "days_since_high")])
    limit_up_streak = _first_num([(snap, "win"), (row, "win"), (snap, "limit_up_streak"), (row, "limit_up_streak")])
    dist_ma20_pct = ((price - ma20) / ma20 * 100.0) if (price > 0 and ma20 > 0) else 0.0
    rs_day = _first_num([(snap, "rs_day"), (row, "rs_day")])

    # K3 数据源对齐：优先读 DailyContext 严格日线计算的 prev_pct，取不到再用分时快照 per1d
    prev_pct_val = _first_num([(snap, "prev_pct"), (row, "prev_pct"), (snap, "per1d"), (row, "per1d")], 0.0)

    # ---- 交易日来源检测 ----
    quote_day = _first_raw([(quote, "trade_date")])
    trade_date_source = "unverified"
    trade_date_unverified = False
    if quote_day is not None and str(quote_day).strip() not in ("", "None", "nan"):
        quote_day = str(quote_day)[:10]
        trade_date_source = "quote_trade_date"
    elif trade_date:
        quote_day = str(trade_date)[:10]
        trade_date_source = "caller_fallback"
    else:
        quote_day = today_str(now)
        trade_date_source = "unverified"
        trade_date_unverified = True

    if len(quote_day) == 8 and quote_day.isdigit():
        quote_day = "{}-{}-{}".format(quote_day[:4], quote_day[4:6], quote_day[6:])

    # 离线消融只接受同一行情源、同一交易日的完整原始字段；不改变线上取值契约。
    raw_day = str(_get(quote, "trade_date")).strip()[:10]
    if raw_day.lower() in ("", "none", "nan", "<na>"):
        for date_key in ("dt", "date"):
            candidate_day = str(_get(quote, date_key)).strip()[:10]
            if candidate_day.lower() not in ("", "none", "nan", "<na>"):
                raw_day = candidate_day
                break
    if len(raw_day) == 8 and raw_day.isdigit():
        raw_day = "{}-{}-{}".format(raw_day[:4], raw_day[4:6], raw_day[6:])
    quote_ts = _first_num([(quote, "server_ts"), (quote, "ts"), (quote, "timestamp")])
    quote_open = _first_num([(quote, "open"), (quote, "open_price")])
    quote_low = _first_num([(quote, "low"), (quote, "low_price")])
    quote_high = _first_num([(quote, "high"), (quote, "high_price")])
    quote_vwap = _first_num([(quote, "vwap")])
    volume_source = str(_get(quote, "volume_source")).strip()
    ratio_source = str(_get(quote, "ratio_source")).strip()
    valid_volume_sources = {"vol", "vol_lots_normalized", "vol_lots_inferred_normalized",
                            "volume_unit_shares_accepted", "volume_unit_lots_normalized",
                            "volume_amount_vwap_shares", "volume_amount_vwap_lots_normalized"}
    valid_ratio_sources = {"vol_ratio", "volume_ratio", "ratio_attr_volume_ratio", "legacy_virtual_volume_ratio"}
    if volume_source.startswith("vol_") or volume_source == "vol":
        quote_volume = _first_num([(quote, "vol"), (quote, "volume")])
    else:
        quote_volume = _first_num([(quote, "volume")])
    if vwap_source == "amount_vol":
        quote_amount = _first_num([(quote, "amount")])
        quote_vwap = quote_amount / (quote_volume * 100.0) if quote_amount > 0 and quote_volume > 0 else 0.0
    quote_ratio = (_first_num([(quote, "vol_ratio"), (quote, "ratio")]) if ratio_source == "vol_ratio"
                   else _first_num([(quote, "volume_ratio"), (quote, "ratio")]) if ratio_source == "volume_ratio"
                   else _first_num([(quote, "ratio")]))
    event_ratio = _first_num([(row, "ratio"), (row, "vol_ratio"), (snap, "vol_ratio")], 1.0)
    declared_vwap_source = str(_get(quote, "vwap_source"))
    quote_source = str(_get(quote, "source")).strip()
    display_ts = _quote_tick_timestamp(quote, raw_day)
    raw_real_volume = _first_num([(quote, "vol")])
    raw_legacy_ratio = _first_num([(quote, "volume")])
    display_ratio = _first_num([(quote, "vol_ratio"), (quote, "volume_ratio")])
    if display_ratio <= 0 and ratio_source in valid_ratio_sources:
        display_ratio = quote_ratio
    if display_ratio <= 0 and raw_real_volume > 500 and 0 < raw_legacy_ratio <= 500 and raw_real_volume != raw_legacy_ratio:
        display_ratio = raw_legacy_ratio
    if raw_real_volume <= 0 and volume_source in valid_volume_sources:
        raw_real_volume = quote_volume
    display_vwap, display_vwap_source = _display_vwap_from_quote(quote, quote_low, quote_high, now, raw_day)
    display_source_valid = bool(
        raw_day == today_str(now) and (not trade_date or raw_day == str(trade_date)[:10])
        and display_ts > 0 and 0 <= now - display_ts <= 20.0 and today_str(display_ts) == raw_day
        and quote_open > 0 and quote_open == day_open and quote_low > 0 and quote_low == day_low
        and quote_high > quote_low and quote_high == day_high and quote_low <= quote_open <= quote_high
        and quote_low <= price <= quote_high and quote_low <= display_vwap <= quote_high
        and raw_real_volume > 0 and display_ratio > 0
        and all(math.isfinite(x) for x in (price, quote_open, quote_low, quote_high, display_vwap, raw_real_volume, display_ratio))
        and str(_get(quote, "open_low_verified")).strip().lower() not in ("false", "0")
        and display_vwap_source != "unavailable"
    )
    quote_seq = _num(_get(quote, "open_low_quote_seq"), 0.0)
    sequence_verified = bool(
        math.isfinite(quote_seq) and quote_seq > 0 and quote_seq.is_integer()
        and str(_get(quote, "open_low_sequence_scope")) == "per_code"
        and _get(quote, "open_low_stream_complete") is True
    )
    ablation_source_verified = bool(
        raw_day == today_str(now) and (not trade_date or raw_day == str(trade_date)[:10])
        and quote_ts > 1e9 and 0 <= now - quote_ts <= 20.0
        and quote_open > 0 and quote_open == day_open and quote_low > 0 and quote_low == day_low
        and quote_high > 0 and quote_high == day_high and quote_vwap > 0 and quote_vwap == vwap
        and quote_ratio > 0 and quote_ratio == event_ratio and quote_volume > 0
        and volume_source in valid_volume_sources and ratio_source in valid_ratio_sources
        and all(math.isfinite(x) for x in (price, quote_open, quote_low, quote_high, quote_vwap, quote_ratio, quote_volume))
        and quote_low <= price <= quote_high and quote_low <= quote_vwap <= quote_high
        and quote_source.lower() not in ("", "none", "nan", "<na>")
        and str(_get(quote, "open_low_verified")).strip().lower() not in ("false", "0")
        and (declared_vwap_source in ("", "None") or declared_vwap_source == vwap_source)
    )

    extra: Dict[str, Any] = {
        "missing": missing,
        "has_rs": has_rs,
        "mkt_ret5": mkt_ret5,
        "prev_pct": prev_pct_val,
        "pct_source": pct_source,
        "reported_pct": raw_pct if raw_pct == raw_pct else None,
        "quote_prev_close": prev_close if prev_close > 0 else None,
        "ts_source": ts_source,
        "trade_date_source": trade_date_source,
        "freshness_unverified": freshness_unverified,
        "trade_date_unverified": trade_date_unverified,
        "day_open_verified": bool(day_open > 0 and day_low > 0 and day_high > day_low and day_low <= day_open <= day_high),
        "vwap_source": vwap_source,
        "open_low_ablation_source_verified": ablation_source_verified,
        "open_low_display_source_valid": display_source_valid,
        "open_low_display_vwap": display_vwap if display_source_valid else 0.0,
        "open_low_display_vwap_source": display_vwap_source if display_source_valid else "unavailable",
        "open_low_display_quote_ts": display_ts if display_source_valid else 0.0,
        "open_low_display_trade_date": raw_day if display_source_valid else "",
        "open_low_display_vol_ratio": display_ratio if display_source_valid else 0.0,
        "open_low_display_quality": "same_row_quote" if display_source_valid else "unknown",
        "open_low_ablation_quote_ts": quote_ts if ablation_source_verified else 0.0,
        "open_low_ablation_volume": quote_volume if ablation_source_verified else 0.0,
        "open_low_ablation_source_identity": [str(source), quote_source,
                                                vwap_source, str(_get(quote, "open_source")),
                                                volume_source, ratio_source] if ablation_source_verified else [],
        "open_low_ablation_quote_seq": int(quote_seq) if ablation_source_verified and sequence_verified else None,
        "open_low_ablation_stream_complete": bool(ablation_source_verified and sequence_verified),
    }
    from ats.fusion.context import STRUCTURE_FIELDS
    extra_keys = set(STRUCTURE_FIELDS) | {
        "lead_score",
        "lead_label",
        "rank",
        "lead_gap_min",
        "is_flag",
        "sector_n",
        "consensus",
        "hunger",
        "ice_days",
        "sector",
        "market_pct", "sector_pct",
        "reclaim_vwap3", "reclaim_vwap5",
        "latent_break",
        "patterns",
        "min_vwap_cushion",
        # 时间轴派生量：随价格每秒变化，结构状态机与形态判定都依赖它们
        "cushion_roll",
        "cushion_now",
        "vwap_hold_ratio",
        "vwap_above_run",
        "box10_hover_break",
        "vwap_zero_touch",
        "day_high",
        "structure_confirmed",
        "temporal_strength",
        "is_prime_leader",
    }
    for k in extra_keys:
        val = _first_raw([(snap, k), (row, k)])
        if val is not None:
            extra[k] = val

    from ats.fusion.observation import build_observation_evidence
    extra["observation_evidence"] = build_observation_evidence(
        row, snap or {}, now, today_str(now), source, today_vwap=vwap)

    return SignalEvent(
        code=str(code or _first_raw([(row, "code"), (snap, "code")]) or ""),
        ts=now,
        source=source,
        price=price,
        vwap=vwap,
        vwap_5d=_first_num([(row, "vwap_cum_5d"), (snap, "vwap_cum_5d"), (row, "vwap_5d"), (snap, "vwap_5d"), (row, "vwap5"), (snap, "vwap5")]),
        vwap_10d=vwap_10d,
        sbc_supp=_first_num([(snap, "sbc_supp_price"), (row, "sbc_supp_price")]),
        sbc_rev=_first_num([(snap, "sbc_rev_price"), (row, "sbc_rev_price")]),
        base_support=base_support,
        resistance=resistance,
        day_open=day_open,
        day_high=day_high,
        day_low=day_low,
        pct=pct,
        vol_ratio=_first_num([(row, "ratio"), (row, "vol_ratio"), (snap, "vol_ratio")], 1.0),
        turnover=_first_num([(row, "turnover"), (row, "turnover_rate"), (snap, "turnover")]),
        amount_wan=amount_wan,
        taker_buy_ratio=taker,
        bid_pressure=bid_p,
        structure_clarity=clarity,
        minutes_above_vwap=_first_num([(snap, "minutes_above_vwap"), (row, "minutes_above_vwap")]),
        slope_score=slope,
        intent_score=intent,
        velocity_pct=_first_num([(snap, "velocity_pct"), (row, "velocity_pct")]),
        segment_vol_inc=_first_num([(snap, "segment_vol_inc"), (row, "segment_vol_inc")]),
        sector_resonance=_first_num([(snap, "sector_resonance"), (row, "sector_resonance")]),
        is_leader=is_leader,
        upper_score=_first_num([(snap, "upper_score"), (row, "upper_score")]),
        ma5=ma5,
        ma10=ma10,
        ma20=ma20,
        ret5d=ret5d,
        ret10d=ret10d,
        ret20d=ret20d,
        days_since_high=days_since_high,
        limit_up_streak=limit_up_streak,
        dist_ma20_pct=dist_ma20_pct,
        launch_ts=float(launch_ts or 0.0),
        freshness_s=freshness,
        trade_date=quote_day,
        rs5=rs5,
        rs_day=rs_day,
        extra=extra,
    )
