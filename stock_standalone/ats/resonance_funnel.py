# -*- coding: utf-8 -*-
"""
ats/resonance_funnel.py — 盘前 80 股核心潜伏池 × 09:25 竞价狙击 + 14:30 尾盘潜伏共振漏斗

设计定位（严格遵守 KISS / YAGNI / 零阻塞原则）：
1. 多源盘前 80 股核心潜伏池（Premarket Core Pool）：
   - 融合 HotPool 强势席位（CORE_LEADER / TREND_WATCH / BOTTOM_WATCH）、
     InStock(9988) 多策略表（自动缓存 + 离线/超时静默降级）、StockSelector 历史选股；
   - 剔除 ST/*ST/退、短线 5 日过热 (>30%) 与低流动性标的（0 < amount < min_amount_yuan），
     多源重叠加权共振分，严格截断 max_size=80。
2. 大盘温度门控（check_regime_gate）与硬否决（check_funnel_hard_veto）：
   - COOLING_EBB / OVERHEATED 仅放行核心龙头；ICE_COLD 仅放行核心龙头或 Open≈Low 确认标的；
   - 封死涨停、高位远离 VWAP (>3% 且涨幅 >6.5%)、弱势破位 (<= -2%) 及 FusionShadow 近期硬否决一律拦截。
3. 两大黄金窗口纯函数（O(|core_pool|) 字典查表，耗时 < 1ms）：
   - 09:25–09:30：evaluate_auction_sniper_candidates（竞价高开 1.0%~4.8% + Open≈Low + 板块共振）
   - 14:30–14:55：evaluate_tail_lurking_candidates（涨幅 0.5%~5.5% + 站稳分时 VWAP + 上影受控）
4. 运行时控制器（ResonanceFunnelController）：
   - 每日预算上限 max_daily_p1（默认 10）、每窗 TopK（默认 5）、同股同窗每日去重、跨日自动清零；
   - 非阻塞异步拉取 InStock 9988，绝不拖慢行情/策略主线程。
"""

from __future__ import annotations

import gzip
import json
import math
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import pandas as pd

from logger_utils import LoggerFactory

logger = LoggerFactory.getLogger("ResonanceFunnel")

INSTOCK_STRATEGY_TABLES: Tuple[str, ...] = (
    "keep_increasing",
    "enter",
    "parking_apron",
    "backtrace_ma250",
    "breakthrough_platform",
    "high_tight_flag",
    "turtle_trade",
)

_HIGH_RELIABILITY_SEATS = frozenset({"CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH"})


def _is_pytest() -> bool:
    import sys

    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _norm_code(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if "." in s:
        s = s.split(".", 1)[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return s[:6]
    return digits.zfill(6)[-6:]


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except Exception:
        return default


def _default_app_root() -> Path:
    try:
        from sys_utils import get_app_root

        return Path(get_app_root())
    except Exception:
        return Path.cwd()


def _default_cache_dir() -> Path:
    return _default_app_root() / "logs" / "signal_tracking"


@dataclass
class CorePoolItem:
    code: str
    name: str = ""
    sources: List[str] = field(default_factory=list)
    confluence_tags: List[str] = field(default_factory=list)
    base_score: float = 0.0
    seat: str = ""
    watch_score: float = 0.0
    open_low_confirmed: bool = False
    amount_yuan: float = 0.0
    sector: str = ""
    trade_date: str = ""


@dataclass
class FunnelCandidate:
    code: str
    name: str
    window: str  # "AUCTION_SNIPER" | "TAIL_LURKING"
    route_id: str  # "funnel:auction_sniper" | "funnel:tail_lurking"
    signal_kind: str  # "AUCTION_SNIPER" | "TAIL_LURKING"
    priority_tier: str  # "P1_ACTION"
    score: float
    price: float
    pct: float
    vwap: float
    sector: str
    sector_resonance: float
    confluence_tags: List[str]
    reason: str
    regime_stage: str


# ---------------------------------------------------------------------------
# 1. 多源加载与盘前 80 股核心潜伏池构建
# ---------------------------------------------------------------------------
def _extract_instock_rows(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("data", "rows", "items", "list", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
    return []


def fetch_instock_9988_candidates(
    base_url: str = "http://192.168.50.60:9988",
    timeout_sec: float = 1.5,
    trade_date: Optional[str] = None,
    cache_dir: Optional[str | Path] = None,
    tables: Tuple[str, ...] = INSTOCK_STRATEGY_TABLES,
) -> Dict[str, Dict[str, Any]]:
    """拉取同机 InStock(9988) 7 大多策略潜伏候选；超时或离线自动读同日缓存并静默降级。"""
    day = trade_date or time.strftime("%Y-%m-%d")
    cdir = Path(cache_dir) if cache_dir else _default_cache_dir()
    cache_file = cdir / f"premarket_instock_cache_{day}.json"

    def _read_cache() -> Dict[str, Dict[str, Any]]:
        try:
            if cache_file.is_file():
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            logger.debug("[ResonanceFunnel] read instock cache failed: %s", exc)
        return {}

    if _is_pytest():
        return _read_cache()

    base = str(base_url or "").rstrip("/")
    if not base:
        return _read_cache()

    merged: Dict[str, Dict[str, Any]] = {}
    any_ok = False
    for tbl in tables:
        url = f"{base}/instock/api_data?name=cn_stock_strategy_{tbl}"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=max(0.3, float(timeout_sec))) as resp:
                if getattr(resp, "status", 200) != 200:
                    continue
                raw = resp.read().decode("utf-8", errors="ignore")
            payload = json.loads(raw)
            rows = _extract_instock_rows(payload)
            any_ok = True
            for r in rows:
                code = _norm_code(r.get("code") or r.get("symbol") or r.get("ts_code"))
                if not code:
                    continue
                item = merged.setdefault(
                    code,
                    {
                        "code": code,
                        "name": str(r.get("name") or "").strip(),
                        "tables": [],
                        "amount_yuan": 0.0,
                        "pct_5d": _safe_float(r.get("rate_5") or r.get("pct_5d"), 0.0),
                        "sector": str(r.get("industry") or r.get("sector") or "").strip(),
                    },
                )
                if tbl not in item["tables"]:
                    item["tables"].append(tbl)
                if not item["name"] and r.get("name"):
                    item["name"] = str(r.get("name")).strip()
                amt = _safe_float(r.get("deal_amount") or r.get("amount"), 0.0)
                if amt > item["amount_yuan"]:
                    item["amount_yuan"] = amt
        except Exception as exc:
            logger.debug("[ResonanceFunnel] fetch %s skipped: %s", tbl, exc)

    if any_ok and merged:
        try:
            cdir.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_file)
        except Exception as exc:
            logger.debug("[ResonanceFunnel] write instock cache skipped: %s", exc)
        return merged

    return _read_cache()


def load_hot_pool_seats_from_dir(hot_pool_dir: str | Path) -> Dict[str, Any]:
    """只读读取最新 hot_pool_*.json manifest 对应的 ui.json.gz 中 seats。"""
    try:
        pdir = Path(hot_pool_dir)
        if not pdir.is_dir():
            return {}
        manifests = sorted(
            f for f in pdir.glob("hot_pool_*.json") if ".checkpoint." not in f.name and ".ui." not in f.name
        )
        if not manifests:
            return {}
        latest = manifests[-1]
        data = json.loads(latest.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("seats"), dict):
            return data["seats"]
        ui_rel = data.get("ui") if isinstance(data, dict) else None
        if not ui_rel:
            return {}
        ui_path = Path(ui_rel)
        if not ui_path.is_absolute():
            ui_path = pdir / ui_rel
        if not ui_path.is_file():
            return {}
        if ui_path.suffix == ".gz":
            with gzip.open(ui_path, "rt", encoding="utf-8") as f:
                ui_data = json.load(f)
        else:
            ui_data = json.loads(ui_path.read_text(encoding="utf-8"))
        seats = ui_data.get("seats") if isinstance(ui_data, dict) else None
        return seats if isinstance(seats, dict) else {}
    except Exception as exc:
        logger.debug("[ResonanceFunnel] load_hot_pool_seats_from_dir skipped: %s", exc)
        return {}


def _is_risk_stock(name: str) -> bool:
    upper = str(name or "").upper()
    return ("ST" in upper) or ("退" in upper)


def _extract_seat_metrics(seat_obj: Any) -> Dict[str, Any]:
    if isinstance(seat_obj, dict):
        seat_name = str(seat_obj.get("seat") or seat_obj.get("stage") or "").strip().upper()
        watch_score = _safe_float(seat_obj.get("watch_score") or seat_obj.get("tracking_score"), 0.0)
        name = str(seat_obj.get("name") or "").strip()
        sector = str(seat_obj.get("primary_sector") or seat_obj.get("sector") or "").strip()
        ev = seat_obj.get("evidence") if isinstance(seat_obj.get("evidence"), dict) else {}
        sel_ev = ev.get("selection_evidence") if isinstance(ev.get("selection_evidence"), dict) else {}
        ss = ev.get("structure_strength") if isinstance(ev.get("structure_strength"), dict) else {}
        dt = ss.get("daily_turnover") if isinstance(ss.get("daily_turnover"), dict) else {}
        amt = max(
            _safe_float(sel_ev.get("liquidity_amount_yuan"), 0.0),
            _safe_float(dt.get("last_amount_yuan"), 0.0),
            _safe_float(seat_obj.get("amount"), 0.0),
        )
        open_low = bool(
            ev.get("open_low_vwap_confirmed")
            or ss.get("open_low_vwap_confirmed")
            or seat_obj.get("open_low_vwap_confirmed")
        )
        pct_5d = _safe_float(seat_obj.get("pct_5d"), 0.0)
        return {
            "seat": seat_name,
            "watch_score": watch_score,
            "name": name,
            "sector": sector,
            "amount_yuan": amt,
            "open_low_confirmed": open_low,
            "pct_5d": pct_5d,
        }

    # 兼容内存 SeatSnapshot 对象
    seat_name = str(getattr(seat_obj, "seat", "") or "").strip().upper()
    watch_score = _safe_float(getattr(seat_obj, "watch_score", 0.0), 0.0)
    name = str(getattr(seat_obj, "name", "") or "").strip()
    sector = str(getattr(seat_obj, "primary_sector", "") or "").strip()
    ev = getattr(seat_obj, "evidence", None)
    ev = ev if isinstance(ev, dict) else {}
    sel_ev = ev.get("selection_evidence") if isinstance(ev.get("selection_evidence"), dict) else {}
    ss = ev.get("structure_strength") if isinstance(ev.get("structure_strength"), dict) else {}
    dt = ss.get("daily_turnover") if isinstance(ss.get("daily_turnover"), dict) else {}
    amt = max(
        _safe_float(sel_ev.get("liquidity_amount_yuan"), 0.0),
        _safe_float(dt.get("last_amount_yuan"), 0.0),
    )
    open_low = bool(ev.get("open_low_vwap_confirmed") or ss.get("open_low_vwap_confirmed"))
    return {
        "seat": seat_name,
        "watch_score": watch_score,
        "name": name,
        "sector": sector,
        "amount_yuan": amt,
        "open_low_confirmed": open_low,
        "pct_5d": 0.0,
    }


def build_premarket_core_pool(
    hot_pool_seats: Optional[Dict[str, Any]] = None,
    instock_map: Optional[Dict[str, Dict[str, Any]]] = None,
    selector_df: Optional[pd.DataFrame] = None,
    trade_date: Optional[str] = None,
    max_size: int = 80,
    min_amount_yuan: float = 1.5e8,
) -> Dict[str, CorePoolItem]:
    """融合 HotPool + InStock(9988) + StockSelector，生成去重且按共振排序的盘前核心潜伏池。"""
    day = trade_date or time.strftime("%Y-%m-%d")
    bucket: Dict[str, Dict[str, Any]] = {}

    def _ensure(code: str) -> Dict[str, Any]:
        return bucket.setdefault(
            code,
            {
                "code": code,
                "name": "",
                "sources": [],
                "tags": [],
                "score": 0.0,
                "seat": "",
                "watch_score": 0.0,
                "open_low_confirmed": False,
                "amount_yuan": 0.0,
                "sector": "",
                "pct_5d": 0.0,
            },
        )

    # 1. HotPool 强势席位
    if isinstance(hot_pool_seats, dict):
        for raw_code, seat_obj in hot_pool_seats.items():
            code = _norm_code(raw_code)
            if not code:
                continue
            m = _extract_seat_metrics(seat_obj)
            seat_name = m["seat"]
            wscore = m["watch_score"]
            open_low = m["open_low_confirmed"]
            if seat_name not in _HIGH_RELIABILITY_SEATS and not open_low:
                continue
            if wscore < 60.0 and seat_name != "CORE_LEADER" and not open_low:
                continue
            rec = _ensure(code)
            if "hotpool" not in rec["sources"]:
                rec["sources"].append("hotpool")
            tag = f"hotpool:{seat_name.lower() or 'seat'}"
            if tag not in rec["tags"]:
                rec["tags"].append(tag)
            if open_low and "hotpool:open_low" not in rec["tags"]:
                rec["tags"].append("hotpool:open_low")
            seat_bonus = {"CORE_LEADER": 25.0, "TREND_WATCH": 12.0, "BOTTOM_WATCH": 8.0}.get(seat_name, 5.0)
            rec["score"] += min(wscore, 100.0) * 0.65 + seat_bonus + (12.0 if open_low else 0.0)
            rec["seat"] = seat_name
            rec["watch_score"] = max(rec["watch_score"], wscore)
            rec["open_low_confirmed"] = rec["open_low_confirmed"] or open_low
            rec["name"] = rec["name"] or m["name"]
            rec["sector"] = rec["sector"] or m["sector"]
            rec["amount_yuan"] = max(rec["amount_yuan"], m["amount_yuan"])
            rec["pct_5d"] = max(rec["pct_5d"], m["pct_5d"])

    # 2. InStock 9988 多策略表
    if isinstance(instock_map, dict):
        for raw_code, info in instock_map.items():
            if not isinstance(info, dict):
                continue
            code = _norm_code(info.get("code") or raw_code)
            if not code:
                continue
            tables = info.get("tables") or []
            if isinstance(tables, str):
                tables = [tables]
            rec = _ensure(code)
            if "instock" not in rec["sources"]:
                rec["sources"].append("instock")
            tbl_cnt = 0
            for tbl in tables:
                t_str = str(tbl).strip()
                if not t_str:
                    continue
                tbl_cnt += 1
                tag = f"instock:{t_str}"
                if tag not in rec["tags"]:
                    rec["tags"].append(tag)
            rec["score"] += 52.0 + min(tbl_cnt, 4) * 9.0
            rec["name"] = rec["name"] or str(info.get("name") or "").strip()
            rec["sector"] = rec["sector"] or str(info.get("sector") or "").strip()
            rec["amount_yuan"] = max(rec["amount_yuan"], _safe_float(info.get("amount_yuan"), 0.0))
            rec["pct_5d"] = max(rec["pct_5d"], _safe_float(info.get("pct_5d"), 0.0))

    # 3. StockSelector / TradingLogger 选股记录
    if isinstance(selector_df, pd.DataFrame) and not selector_df.empty:
        for _, row in selector_df.iterrows():
            code = _norm_code(row.get("code") or row.get("symbol"))
            if not code:
                continue
            rec = _ensure(code)
            if "selector" not in rec["sources"]:
                rec["sources"].append("selector")
            if "selector:top" not in rec["tags"]:
                rec["tags"].append("selector:top")
            s_val = _safe_float(row.get("score"), 65.0)
            rec["score"] += 28.0 + min(max(s_val, 0.0), 100.0) * 0.42
            rec["name"] = rec["name"] or str(row.get("name") or "").strip()
            rec["sector"] = rec["sector"] or str(row.get("sector") or row.get("category") or "").strip()
            rec["amount_yuan"] = max(rec["amount_yuan"], _safe_float(row.get("amount"), 0.0))
            rec["pct_5d"] = max(rec["pct_5d"], _safe_float(row.get("pct_5d"), 0.0))

    # 4. 风险/过热/流动性过滤 + 多源共振加分 + TopK 截断
    candidates: List[CorePoolItem] = []
    for code, rec in bucket.items():
        if _is_risk_stock(rec["name"]):
            continue
        if rec["pct_5d"] > 30.0:
            continue
        if 0.0 < rec["amount_yuan"] < float(min_amount_yuan):
            continue
        multi_bonus = max(0, len(rec["sources"]) - 1) * 15.0
        final_score = round(rec["score"] + multi_bonus, 2)
        candidates.append(
            CorePoolItem(
                code=code,
                name=rec["name"],
                sources=rec["sources"],
                confluence_tags=rec["tags"],
                base_score=final_score,
                seat=rec["seat"],
                watch_score=round(rec["watch_score"], 2),
                open_low_confirmed=bool(rec["open_low_confirmed"]),
                amount_yuan=rec["amount_yuan"],
                sector=rec["sector"],
                trade_date=day,
            )
        )

    candidates.sort(key=lambda x: (-x.base_score, x.code))
    if max_size > 0:
        candidates = candidates[: int(max_size)]
    return {c.code: c for c in candidates}


# ---------------------------------------------------------------------------
# 2. 大盘温度门控与硬否决器
# ---------------------------------------------------------------------------
def _extract_regime_stage(regime: Any) -> str:
    if regime is None:
        return "WARMING"
    if isinstance(regime, dict):
        return str(regime.get("stage") or "WARMING").strip().upper()
    return str(getattr(regime, "stage", "WARMING") or "WARMING").strip().upper()


def check_regime_gate(
    regime: Any,
    is_core_leader: bool = False,
    open_low_confirmed: bool = False,
) -> Tuple[bool, str]:
    """大盘温度门控：退潮/过热锁死非龙头追高，冰点期仅放行核心龙头或 Open≈Low 强结构。"""
    stage = _extract_regime_stage(regime)
    if stage in ("COOLING_EBB", "EBB"):
        if is_core_leader:
            return True, f"regime_ok:{stage}_core_leader"
        return False, "regime_ebb_block_non_leader"
    if stage in ("OVERHEATED", "OVERHEAT"):
        if is_core_leader:
            return True, f"regime_ok:{stage}_core_leader"
        return False, "regime_overheat_block_chase"
    if stage in ("ICE_COLD", "ICE"):
        if is_core_leader or open_low_confirmed:
            return True, f"regime_ok:{stage}_defensive_leader"
        return False, "regime_ice_defensive"
    return True, f"regime_ok:{stage}"


def _is_20cm(code: str) -> bool:
    return str(code).startswith(("300", "301", "688", "689"))


def check_funnel_hard_veto(
    code: str,
    pct: float,
    price: float,
    vwap: float = 0.0,
    last_veto_by_code: Optional[Dict[str, Tuple[float, str]]] = None,
    now_ts: Optional[float] = None,
) -> Tuple[bool, str]:
    """硬否决器：涨停封死、远离 VWAP 追高、日内弱势破位与 FusionShadow 近期硬否决。"""
    c6 = _norm_code(code)
    limit_pct = 19.6 if _is_20cm(c6) else 9.7
    if pct >= limit_pct:
        return True, "limit_up_locked"

    if vwap > 0.0 and price > 0.0:
        bias_pct = (price / vwap - 1.0) * 100.0
        if pct > 6.5 and bias_pct > 3.0:
            return True, "overextended_above_vwap"

    if pct <= -2.0:
        return True, "weak_breakdown"

    if isinstance(last_veto_by_code, dict) and c6 in last_veto_by_code:
        ts_now = float(now_ts if now_ts is not None else time.time())
        try:
            v_ts, v_reason = last_veto_by_code[c6]
            if (ts_now - float(v_ts or 0.0)) <= 120.0 and v_reason:
                return True, f"fusion_veto:{v_reason}"
        except Exception:
            pass

    return False, ""


# ---------------------------------------------------------------------------
# 3. 两大黄金窗口纯函数评估器
# ---------------------------------------------------------------------------
def _build_snap_lookup(df_snap: Optional[pd.DataFrame], target_codes: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """仅从全市场快照提取核心池标的行，时间复杂度 O(N) 构建下标映射，零全表复制。"""
    if df_snap is None or not isinstance(df_snap, pd.DataFrame) or df_snap.empty:
        return {}
    targets = set(target_codes)
    if not targets:
        return {}

    has_code_col = "code" in df_snap.columns
    index_vals = df_snap["code"].tolist() if has_code_col else df_snap.index.tolist()
    pos_map: Dict[str, int] = {}
    for idx_i, raw_c in enumerate(index_vals):
        c6 = _norm_code(raw_c)
        if c6 in targets and c6 not in pos_map:
            pos_map[c6] = idx_i

    out: Dict[str, Dict[str, Any]] = {}
    for c6, idx_i in pos_map.items():
        row_s = df_snap.iloc[idx_i]
        out[c6] = row_s.to_dict()
    return out


def _extract_row_quote(row: Dict[str, Any]) -> Tuple[float, float, float, float, float, float, float, float, str]:
    price = _safe_float(row.get("trade") or row.get("price") or row.get("close"), 0.0)
    open_px = _safe_float(row.get("open"), 0.0)
    low_px = _safe_float(row.get("low"), 0.0)
    high_px = _safe_float(row.get("high"), 0.0)
    pct = _safe_float(row.get("percent") if row.get("percent") is not None else row.get("pct"), 0.0)
    vwap = _safe_float(row.get("vwap") or row.get("nclose") or row.get("twap"), 0.0)
    vol = _safe_float(row.get("volume") if row.get("volume") is not None else row.get("vol"), 0.0)
    amt = _safe_float(row.get("amount"), 0.0)
    name = str(row.get("name") or "").strip()
    return price, open_px, low_px, high_px, pct, vwap, vol, amt, name


def _is_open_approx_low(open_px: float, low_px: float, price: float) -> bool:
    if open_px <= 0.0 or low_px <= 0.0 or price < open_px * 0.997:
        return False
    return (open_px - low_px) <= 0.015 or low_px >= open_px * 0.998


def evaluate_auction_sniper_candidates(
    df_snap: Optional[pd.DataFrame],
    core_pool: Dict[str, CorePoolItem],
    cross_map: Optional[Dict[str, Dict[str, Any]]] = None,
    regime: Any = None,
    last_veto_by_code: Optional[Dict[str, Tuple[float, str]]] = None,
    top_k: int = 5,
    now_ts: Optional[float] = None,
) -> List[FunnelCandidate]:
    """09:25–09:30 竞价狙击漏斗：核心池 × 高开 1.0%~4.8% × Open≈Low / 板块共振。"""
    if not core_pool or df_snap is None or df_snap.empty:
        return []

    rows_map = _build_snap_lookup(df_snap, core_pool.keys())
    if not rows_map:
        return []

    stage = _extract_regime_stage(regime)
    results: List[FunnelCandidate] = []
    has_vol_col = any(c in df_snap.columns for c in ("volume", "vol", "amount"))

    for code, item in core_pool.items():
        row = rows_map.get(code)
        if not row:
            continue
        price, open_px, low_px, _high_px, pct, vwap, vol, amt, row_name = _extract_row_quote(row)
        if price <= 0.0:
            continue
        if not (1.0 <= pct <= 4.8):
            continue
        if has_vol_col and vol <= 0.0 and amt <= 0.0:
            continue

        cinfo = (cross_map or {}).get(code) or {}
        is_leader = bool(cinfo.get("is_leader") or item.seat == "CORE_LEADER")
        open_low = _is_open_approx_low(open_px, low_px, price) or item.open_low_confirmed

        gate_ok, _gate_msg = check_regime_gate(regime, is_core_leader=is_leader, open_low_confirmed=open_low)
        if not gate_ok:
            continue

        vetoed, _v_reason = check_funnel_hard_veto(
            code, pct=pct, price=price, vwap=vwap, last_veto_by_code=last_veto_by_code, now_ts=now_ts
        )
        if vetoed:
            continue

        sec_res = _safe_float(cinfo.get("sector_resonance"), 0.0)
        sector = str(cinfo.get("sector") or item.sector or "").strip()
        score = round(
            item.base_score * 0.45
            + sec_res * 0.30
            + min(pct * 5.0, 20.0)
            + (12.0 if open_low else 0.0)
            + (10.0 if is_leader else 0.0),
            2,
        )
        tags = list(item.confluence_tags)
        if open_low and "open_approx_low" not in tags:
            tags.append("open_approx_low")
        if sec_res >= 65.0 and "sector_resonance" not in tags:
            tags.append("sector_resonance")

        reason_parts = [
            f"核心池[{','.join(item.sources) or 'pool'}]",
            f"竞价+{pct:.2f}%",
        ]
        if open_low:
            reason_parts.append("Open≈Low强结构")
        if sector and sec_res > 0:
            reason_parts.append(f"板块[{sector}]共振{sec_res:.0f}")
        if is_leader:
            reason_parts.append("领涨核心")

        results.append(
            FunnelCandidate(
                code=code,
                name=row_name or item.name or code,
                window="AUCTION_SNIPER",
                route_id="funnel:auction_sniper",
                signal_kind="AUCTION_SNIPER",
                priority_tier="P1_ACTION",
                score=score,
                price=price,
                pct=pct,
                vwap=vwap,
                sector=sector,
                sector_resonance=sec_res,
                confluence_tags=tags,
                reason=" | ".join(reason_parts),
                regime_stage=stage,
            )
        )

    results.sort(key=lambda c: (-c.score, c.code))
    return results[: max(1, int(top_k))] if top_k > 0 else results


def evaluate_tail_lurking_candidates(
    df_snap: Optional[pd.DataFrame],
    core_pool: Dict[str, CorePoolItem],
    cross_map: Optional[Dict[str, Dict[str, Any]]] = None,
    regime: Any = None,
    last_veto_by_code: Optional[Dict[str, Tuple[float, str]]] = None,
    top_k: int = 5,
    now_ts: Optional[float] = None,
) -> List[FunnelCandidate]:
    """14:30–14:55 尾盘潜伏漏斗：核心池 × 涨幅 0.5%~5.5% × 站稳分时 VWAP × 上影受控。"""
    if not core_pool or df_snap is None or df_snap.empty:
        return []

    rows_map = _build_snap_lookup(df_snap, core_pool.keys())
    if not rows_map:
        return []

    stage = _extract_regime_stage(regime)
    results: List[FunnelCandidate] = []

    for code, item in core_pool.items():
        row = rows_map.get(code)
        if not row:
            continue
        price, open_px, low_px, high_px, pct, vwap, _vol, _amt, row_name = _extract_row_quote(row)
        if price <= 0.0:
            continue
        if not (0.5 <= pct <= 5.5):
            continue
        # 尾盘必须有效站稳分时 VWAP 且不远离成本区 (>3.0%)
        if vwap <= 0.0 or price < vwap * 0.998:
            continue
        bias_vwap_pct = (price / vwap - 1.0) * 100.0
        if bias_vwap_pct > 3.0:
            continue
        # 上影回落受控：从最高点回落不超过 2.5%
        if high_px > 0.0 and ((high_px - price) / high_px * 100.0) > 2.5:
            continue

        cinfo = (cross_map or {}).get(code) or {}
        is_leader = bool(cinfo.get("is_leader") or item.seat == "CORE_LEADER")
        open_low = _is_open_approx_low(open_px, low_px, price) or item.open_low_confirmed

        gate_ok, _gate_msg = check_regime_gate(regime, is_core_leader=is_leader, open_low_confirmed=open_low)
        if not gate_ok:
            continue

        vetoed, _v_reason = check_funnel_hard_veto(
            code, pct=pct, price=price, vwap=vwap, last_veto_by_code=last_veto_by_code, now_ts=now_ts
        )
        if vetoed:
            continue

        sec_res = _safe_float(cinfo.get("sector_resonance"), 0.0)
        sector = str(cinfo.get("sector") or item.sector or "").strip()
        # 2.5% 左右温和换手潜伏得分最高
        sweet_pct_bonus = max(0.0, 10.0 - abs(pct - 2.5) * 2.5)
        score = round(
            item.base_score * 0.45
            + sec_res * 0.25
            + (15.0 if open_low else 0.0)
            + (10.0 if is_leader else 0.0)
            + sweet_pct_bonus,
            2,
        )
        tags = list(item.confluence_tags)
        if open_low and "open_approx_low" not in tags:
            tags.append("open_approx_low")
        if "vwap_hold" not in tags:
            tags.append("vwap_hold")

        reason_parts = [
            f"核心池[{','.join(item.sources) or 'pool'}]",
            f"尾盘+{pct:.2f}%",
            f"站稳均线+{bias_vwap_pct:.2f}%",
        ]
        if open_low:
            reason_parts.append("Open≈Low支撑")
        if sector and sec_res > 0:
            reason_parts.append(f"板块[{sector}]共振{sec_res:.0f}")

        results.append(
            FunnelCandidate(
                code=code,
                name=row_name or item.name or code,
                window="TAIL_LURKING",
                route_id="funnel:tail_lurking",
                signal_kind="TAIL_LURKING",
                priority_tier="P1_ACTION",
                score=score,
                price=price,
                pct=pct,
                vwap=vwap,
                sector=sector,
                sector_resonance=sec_res,
                confluence_tags=tags,
                reason=" | ".join(reason_parts),
                regime_stage=stage,
            )
        )

    results.sort(key=lambda c: (-c.score, c.code))
    return results[: max(1, int(top_k))] if top_k > 0 else results


# ---------------------------------------------------------------------------
# 4. 运行时共振漏斗控制器（窗口门控 + 每日 P1 预算 + 异步预热）
# ---------------------------------------------------------------------------
class ResonanceFunnelController:
    """每日仅在 09:25–09:30 与 14:30–14:55 窗口放行核心 P1 共振信号，严格控制噪声。"""

    def __init__(
        self,
        max_daily_p1: int = 10,
        top_k_per_window: int = 5,
        enable_instock_http: bool = True,
        instock_base_url: str = "http://192.168.50.60:9988",
        cache_dir: Optional[str | Path] = None,
        max_pool_size: int = 80,
    ):
        self.max_daily_p1 = max(1, int(max_daily_p1))
        self.top_k_per_window = max(1, int(top_k_per_window))
        self.enable_instock_http = bool(enable_instock_http)
        self.instock_base_url = str(instock_base_url or "")
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.max_pool_size = max(10, int(max_pool_size))

        self._lock = threading.Lock()
        self._trade_date: str = ""
        self._core_pool: Dict[str, CorePoolItem] = {}
        self._instock_cache: Dict[str, Dict[str, Any]] = {}
        self._instock_fetch_started_date: str = ""
        self._emitted_keys: Set[Tuple[str, str]] = set()
        self._emitted_count: int = 0
        self._emitted_today: List[FunnelCandidate] = []

    def _reset_day_if_needed(self, day: str) -> None:
        if self._trade_date != day:
            self._trade_date = day
            self._core_pool = {}
            self._instock_cache = {}
            self._emitted_keys.clear()
            self._emitted_count = 0
            self._emitted_today.clear()

    def get_core_pool(self) -> Dict[str, CorePoolItem]:
        with self._lock:
            return dict(self._core_pool)

    def get_emitted_today(self) -> List[FunnelCandidate]:
        with self._lock:
            return list(self._emitted_today)

    def ensure_core_pool(
        self,
        trade_date: str,
        hot_pool_seats: Optional[Dict[str, Any]] = None,
        selector_df: Optional[pd.DataFrame] = None,
        hot_pool_dir: Optional[str | Path] = None,
        async_instock: bool = True,
    ) -> Dict[str, CorePoolItem]:
        """构建或复用当日核心潜伏池；先零阻塞同步构建，再可选后台异步补全 InStock 9988。"""
        with self._lock:
            self._reset_day_if_needed(trade_date)
            if self._core_pool:
                return dict(self._core_pool)
            instock_snapshot = dict(self._instock_cache)
            need_bg_instock = (
                self.enable_instock_http
                and not _is_pytest()
                and self._instock_fetch_started_date != trade_date
            )
            if need_bg_instock:
                self._instock_fetch_started_date = trade_date

        seats = hot_pool_seats
        if not seats and hot_pool_dir:
            seats = load_hot_pool_seats_from_dir(hot_pool_dir)

        pool = build_premarket_core_pool(
            hot_pool_seats=seats,
            instock_map=instock_snapshot,
            selector_df=selector_df,
            trade_date=trade_date,
            max_size=self.max_pool_size,
        )
        with self._lock:
            if self._trade_date == trade_date and not self._core_pool:
                self._core_pool = pool

        if need_bg_instock:
            if async_instock:
                t = threading.Thread(
                    target=self._async_refresh_instock,
                    args=(trade_date, seats, selector_df),
                    daemon=True,
                    name="ResonanceInStockSync",
                )
                t.start()
            else:
                self._async_refresh_instock(trade_date, seats, selector_df)

        with self._lock:
            return dict(self._core_pool)

    def _async_refresh_instock(
        self,
        trade_date: str,
        hot_pool_seats: Optional[Dict[str, Any]],
        selector_df: Optional[pd.DataFrame],
    ) -> None:
        try:
            instock_map = fetch_instock_9988_candidates(
                base_url=self.instock_base_url,
                timeout_sec=1.5,
                trade_date=trade_date,
                cache_dir=self.cache_dir,
            )
            if not instock_map:
                return
            rebuilt = build_premarket_core_pool(
                hot_pool_seats=hot_pool_seats,
                instock_map=instock_map,
                selector_df=selector_df,
                trade_date=trade_date,
                max_size=self.max_pool_size,
            )
            with self._lock:
                if self._trade_date == trade_date:
                    self._instock_cache = instock_map
                    self._core_pool = rebuilt
            logger.info(
                "[ResonanceFunnel] 盘前核心潜伏池异步补全完成: %s 共 %d 股 (InStock=%d)",
                trade_date,
                len(rebuilt),
                len(instock_map),
            )
        except Exception as exc:
            logger.debug("[ResonanceFunnel] async refresh instock skipped: %s", exc)

    def step(
        self,
        df_snap: Optional[pd.DataFrame],
        cross_map: Optional[Dict[str, Dict[str, Any]]] = None,
        regime: Any = None,
        hot_pool_seats: Optional[Dict[str, Any]] = None,
        selector_df: Optional[pd.DataFrame] = None,
        last_veto_by_code: Optional[Dict[str, Tuple[float, str]]] = None,
        now_ts: Optional[float] = None,
        hhmm_override: Optional[int] = None,
        trade_date: Optional[str] = None,
        hot_pool_dir: Optional[str | Path] = None,
    ) -> List[FunnelCandidate]:
        """在每个行情截面节拍评估共振漏斗；非黄金窗口耗时 <0.05ms。"""
        ts_val = float(now_ts if now_ts is not None else time.time())
        lt = time.localtime(ts_val)
        day = trade_date or time.strftime("%Y-%m-%d", lt)
        hhmm = int(hhmm_override) if hhmm_override is not None else (lt.tm_hour * 100 + lt.tm_min)

        if 915 <= hhmm < 925:
            self.ensure_core_pool(
                trade_date=day,
                hot_pool_seats=hot_pool_seats,
                selector_df=selector_df,
                hot_pool_dir=hot_pool_dir,
                async_instock=True,
            )
            return []

        if 925 <= hhmm <= 930:
            window = "AUCTION_SNIPER"
        elif 1430 <= hhmm <= 1455:
            window = "TAIL_LURKING"
        else:
            return []

        with self._lock:
            self._reset_day_if_needed(day)
            if self._emitted_count >= self.max_daily_p1:
                return []

        pool = self.ensure_core_pool(
            trade_date=day,
            hot_pool_seats=hot_pool_seats,
            selector_df=selector_df,
            hot_pool_dir=hot_pool_dir,
            async_instock=True,
        )
        if not pool or df_snap is None or getattr(df_snap, "empty", True):
            return []

        if window == "AUCTION_SNIPER":
            ranked = evaluate_auction_sniper_candidates(
                df_snap=df_snap,
                core_pool=pool,
                cross_map=cross_map,
                regime=regime,
                last_veto_by_code=last_veto_by_code,
                top_k=self.top_k_per_window,
                now_ts=ts_val,
            )
        else:
            ranked = evaluate_tail_lurking_candidates(
                df_snap=df_snap,
                core_pool=pool,
                cross_map=cross_map,
                regime=regime,
                last_veto_by_code=last_veto_by_code,
                top_k=self.top_k_per_window,
                now_ts=ts_val,
            )

        accepted: List[FunnelCandidate] = []
        with self._lock:
            self._reset_day_if_needed(day)
            for cand in ranked:
                if self._emitted_count >= self.max_daily_p1:
                    break
                key = (cand.code, window)
                if key in self._emitted_keys:
                    continue
                self._emitted_keys.add(key)
                self._emitted_count += 1
                self._emitted_today.append(cand)
                accepted.append(cand)
        return accepted
