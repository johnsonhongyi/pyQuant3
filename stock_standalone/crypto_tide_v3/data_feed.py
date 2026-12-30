# -*- coding: utf-8 -*-
"""
crypto_tide_v3/data_feed.py
---------------------------
24×7 多源加密行情客户端与智能代理自适应路由。

设计要点：
1. 复用 `JSONData.global_market_data.get_proxy_config()` 读取全局代理配置；
2. `AdaptiveRouteSession` 禁用系统隐式环境变量代理（`trust_env = False`），支持：
   - `auto`（默认）：配置代理开启且未熔断时优先试代理（2.5s 连接超时），
     遇 `ProxyError` / `ConnectTimeout` 立即熔断代理 120s 并无缝降级直连；
   - `proxy`：仅走配置代理；
   - `direct`：强制直连；
3. 4 源容错拉取（按优先级）：Binance → Gate.io → HTX → Yahoo Finance；
4. 所有 K 线统一标准化为 NumPy 结构化数组 `BAR_DTYPE`：
   `(ts_sec: int64, open, high, low, close, volume, quote_vol: float32)`，
   严格升序去重、剔除 `NaN / <=0 / 未来 ts (> now + 120s)`；
5. 每次拉取返回明确元数据：`source`, `route`, `freshness`, `latency_ms`, `error`, `fetch_ts`。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import numpy as np
import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger("crypto_tide_v3.data_feed")

BAR_DTYPE = np.dtype([
    ("ts_sec", "<i8"),
    ("open", "<f4"),
    ("high", "<f4"),
    ("low", "<f4"),
    ("close", "<f4"),
    ("volume", "<f4"),
    ("quote_vol", "<f4"),
])

FRESH_LIVE = "LIVE"
FRESH_BACKFILL = "BACKFILL"
FRESH_STALE = "STALE"
FRESH_ERROR = "ERROR"

_DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) CryptoTideV3/1.0",
    "Accept": "application/json",
}

SUPPORTED_INTERVALS: Tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")

_INTERVAL_STEP_SEC: Dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
    "1w": 604800,
    "1M": 2592000,
}

_GATE_INTERVAL_MAP: Dict[str, str] = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "4h": "4h",
    "1d": "1d",
    "1w": "7d",
    "1M": "30d",
}

_HTX_INTERVAL_MAP: Dict[str, str] = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "60min",
    "4h": "4hour",
    "1d": "1day",
    "1w": "1week",
    "1M": "1mon",
}

_YAHOO_INTERVAL_MAP: Dict[str, str] = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "1d": "1d",
    "1w": "1wk",
    "1M": "1mo",
}

_YAHOO_DEFAULT_RANGE: Dict[str, str] = {
    "1m": "2d",
    "5m": "5d",
    "15m": "1mo",
    "30m": "1mo",
    "1h": "3mo",
    "1d": "1y",
    "1w": "5y",
    "1M": "10y",
}


def normalize_interval(raw: str) -> str:
    """规范化 K 线周期字符串，严格区分 '1m' (分钟) 与 '1M' (月线)。"""
    s = str(raw or "").strip()
    if s in ("1M", "M", "1mo", "1mon", "month", "MONTH", "Month"):
        return "1M"
    low = s.lower()
    if low in ("1w", "w", "wk", "week", "7d"):
        return "1w"
    if low in ("1d", "d", "day", "daily"):
        return "1d"
    if low in ("4h", "4hour"):
        return "4h"
    if low in ("1h", "h", "60m", "60min"):
        return "1h"
    if low in ("30m", "30min"):
        return "30m"
    if low in ("15m", "15min"):
        return "15m"
    if low in ("5m", "5min"):
        return "5m"
    return "1m"


def empty_bars() -> np.ndarray:
    return np.empty(0, dtype=BAR_DTYPE)


def normalize_bars(
    rows: Sequence[Tuple[int, float, float, float, float, float, float]],
    *,
    now_sec: Optional[float] = None,
    max_future_sec: int = 120,
) -> np.ndarray:
    """将原始 bar 元组列表清洗、过滤异常/未来时间戳、升序去重并转为 BAR_DTYPE。"""
    if not rows:
        return empty_bars()
    upper_ts = int((now_sec if now_sec is not None else time.time()) + max_future_sec)
    dedup: Dict[int, Tuple[float, float, float, float, float, float]] = {}
    for r in rows:
        try:
            ts = int(r[0])
            o = float(r[1])
            h = float(r[2])
            l = float(r[3])
            c = float(r[4])
            v = float(r[5])
            qv = float(r[6])
        except (TypeError, ValueError, IndexError):
            continue
        if ts <= 0 or ts > upper_ts:
            continue
        if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(l) and math.isfinite(c)):
            continue
        if o <= 0.0 or h <= 0.0 or l <= 0.0 or c <= 0.0:
            continue
        if not math.isfinite(v) or v < 0.0:
            v = 0.0
        if not math.isfinite(qv) or qv <= 0.0:
            qv = max(0.0, c * v)
        if h < max(o, c):
            h = max(o, c)
        if l > min(o, c):
            l = min(o, c)
        dedup[ts] = (o, h, l, c, v, qv)

    if not dedup:
        return empty_bars()
    sorted_ts = sorted(dedup.keys())
    arr = np.empty(len(sorted_ts), dtype=BAR_DTYPE)
    for i, ts in enumerate(sorted_ts):
        o, h, l, c, v, qv = dedup[ts]
        arr[i]["ts_sec"] = ts
        arr[i]["open"] = o
        arr[i]["high"] = h
        arr[i]["low"] = l
        arr[i]["close"] = c
        arr[i]["volume"] = v
        arr[i]["quote_vol"] = qv
    return arr


def merge_bars(existing: Optional[np.ndarray], incoming: Optional[np.ndarray]) -> np.ndarray:
    """合并两段 BAR_DTYPE 数组，按 ts_sec 升序去重（incoming 覆盖同 ts 旧记录）。"""
    has_old = existing is not None and len(existing) > 0
    has_new = incoming is not None and len(incoming) > 0
    if not has_old and not has_new:
        return empty_bars()
    if not has_old:
        return np.array(incoming, dtype=BAR_DTYPE, copy=True)
    if not has_new:
        return np.array(existing, dtype=BAR_DTYPE, copy=True)

    # incoming 放后面，利用 unique 取最后一次出现索引
    comb = np.concatenate([existing.astype(BAR_DTYPE, copy=False), incoming.astype(BAR_DTYPE, copy=False)])
    ts_arr = comb["ts_sec"]
    # 反转后取第一次出现，等价于保留最后一次出现（incoming 优先）
    rev_ts = ts_arr[::-1]
    _, rev_idx = np.unique(rev_ts, return_index=True)
    keep_idx = (len(comb) - 1) - rev_idx
    keep_idx.sort()
    return np.ascontiguousarray(comb[keep_idx], dtype=BAR_DTYPE)


def _symbol_to_gate(symbol: str) -> str:
    s = symbol.upper()
    if s.endswith("USDT"):
        return f"{s[:-4]}_USDT"
    return s


def _symbol_to_htx(symbol: str) -> str:
    return symbol.lower()


_YAHOO_SYMBOL_OVERRIDES: Dict[str, str] = {
    "TONUSDT": "TON11419-USD",
    "SUIUSDT": "SUI20947-USD",
    "APTUSDT": "APT21794-USD",
    "PEPEUSDT": "PEPE24478-USD",
    "WIFUSDT": "WIF28752-USD",
    "TAOUSDT": "TAO22974-USD",
    "ARBUSDT": "ARB11841-USD",
}


def _symbol_to_yahoo(symbol: str) -> str:
    s = symbol.upper()
    if s in _YAHOO_SYMBOL_OVERRIDES:
        return _YAHOO_SYMBOL_OVERRIDES[s]
    if s.endswith("USDT"):
        return f"{s[:-4]}-USD"
    return s


def _default_proxy_provider() -> Dict[str, Any]:
    try:
        from JSONData.global_market_data import get_proxy_config
        cfg = get_proxy_config()
        if isinstance(cfg, dict):
            return {
                "enabled": bool(cfg.get("enabled", False)),
                "proxy_url": str(cfg.get("proxy_url", "") or "").strip(),
            }
    except Exception:
        pass
    return {"enabled": False, "proxy_url": ""}


class AdaptiveRouteSession:
    """智能代理/直连自适应 HTTP Session，线程独立连接池 + 主机级冷却 + 连续读超时去重熔断。"""

    PROXY_COOLDOWN_SEC = 120.0
    READ_TIMEOUT_TRIP_THRESHOLD = 2

    def __init__(
        self,
        *,
        network_mode: str = "auto",
        proxy_provider: Optional[Callable[[], Dict[str, Any]]] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.network_mode = str(network_mode or "auto").lower()
        if self.network_mode not in ("auto", "proxy", "direct"):
            self.network_mode = "auto"
        self._proxy_provider = proxy_provider or _default_proxy_provider
        self._injected_session: Optional[requests.Session] = session
        if self._injected_session is not None:
            self._injected_session.trust_env = False
        self._tls = threading.local()
        self._proxy_breaker_until: float = 0.0
        self._proxy_read_timeout_streak: int = 0
        self._host_cooldown_until: Dict[Tuple[str, str], float] = {}
        self.last_route: str = "direct"
        self.last_proxy_error: str = ""

    def _get_session(self) -> requests.Session:
        if self._injected_session is not None:
            return self._injected_session
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.trust_env = False
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._tls.session = sess
        return sess

    @staticmethod
    def _host_of(url_or_base: str) -> str:
        s = str(url_or_base or "").strip()
        if not s:
            return ""
        parsed = urlparse(s if "://" in s else f"https://{s}")
        return (parsed.hostname or s).lower()

    def is_host_cooled(self, url_or_base: str) -> bool:
        host = self._host_of(url_or_base)
        if not host:
            return False
        now = time.time()
        with self._lock:
            until = self._host_cooldown_until.get((self.network_mode, host), 0.0)
            if until <= now:
                self._host_cooldown_until.pop((self.network_mode, host), None)
                return False
            return True

    def mark_host_error(self, url_or_base: str, exc: Exception) -> None:
        host = self._host_of(url_or_base)
        if not host:
            return
        ttl = 30.0
        if isinstance(exc, requests.exceptions.HTTPError):
            resp = getattr(exc, "response", None)
            code = int(getattr(resp, "status_code", 0) or 0)
            if code in (451, 403):
                ttl = 600.0
            elif code in (429, 418):
                ttl = 120.0
            else:
                ttl = 20.0
        with self._lock:
            self._host_cooldown_until[(self.network_mode, host)] = max(
                self._host_cooldown_until.get((self.network_mode, host), 0.0),
                time.time() + ttl,
            )

    def mark_host_ok(self, url_or_base: str) -> None:
        host = self._host_of(url_or_base)
        if not host:
            return
        with self._lock:
            self._host_cooldown_until.pop((self.network_mode, host), None)

    def set_network_mode(self, mode: str) -> None:
        m = str(mode or "auto").lower()
        if m in ("auto", "proxy", "direct"):
            with self._lock:
                self.network_mode = m
                self._proxy_read_timeout_streak = 0
                self._host_cooldown_until.clear()

    def reset_route_health(self) -> None:
        with self._lock:
            self._proxy_breaker_until = 0.0
            self._proxy_read_timeout_streak = 0
            self._host_cooldown_until.clear()
            self.last_proxy_error = ""

    def get_route_status(self) -> Dict[str, Any]:
        with self._lock:
            cfg = self._proxy_provider() or {}
            now = time.time()
            breaker_left = max(0.0, self._proxy_breaker_until - now)
            cooled = sorted({
                h for (m, h), until in self._host_cooldown_until.items()
                if m == self.network_mode and until > now
            })
            return {
                "network_mode": self.network_mode,
                "proxy_configured": bool(cfg.get("enabled") and cfg.get("proxy_url")),
                "proxy_url": str(cfg.get("proxy_url", "") or ""),
                "proxy_breaker_remaining_sec": round(breaker_left, 1),
                "cooled_hosts": cooled,
                "last_route": self.last_route,
                "last_proxy_error": self.last_proxy_error,
            }

    def get_json(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        timeout: Tuple[float, float] = (2.5, 8.0),
    ) -> Tuple[Any, str]:
        """发起 GET JSON 请求，返回 `(parsed_json, route_used)`。"""
        with self._lock:
            mode = self.network_mode
            cfg = self._proxy_provider() or {}
            proxy_enabled = bool(cfg.get("enabled") and cfg.get("proxy_url"))
            proxy_url = str(cfg.get("proxy_url", "") or "").strip()
            breaker_until = self._proxy_breaker_until

        proxy_dict = {"http": proxy_url, "https": proxy_url} if (proxy_enabled and proxy_url) else None
        now = time.time()

        routes: List[Tuple[str, Optional[Dict[str, str]]]] = []
        if mode == "direct":
            routes = [("direct", None)]
        elif mode == "proxy":
            if not proxy_dict:
                raise RuntimeError("当前设置为仅代理模式，但全局代理未启用或地址为空")
            routes = [("proxy", proxy_dict)]
        else:
            # auto：优先代理（未熔断时），遇错立即降级直连
            if proxy_dict and now >= breaker_until:
                routes = [("proxy", proxy_dict), ("direct", None)]
            else:
                routes = [("direct", None)]

        sess = self._get_session()
        last_exc: Optional[Exception] = None
        for route_name, prx in routes:
            req_timeout = (2.5, timeout[1]) if (route_name == "proxy" and mode == "auto") else timeout
            try:
                resp = sess.get(
                    url,
                    params=params,
                    headers=_DEFAULT_HEADERS,
                    proxies=prx,
                    timeout=req_timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                with self._lock:
                    self.last_route = route_name
                    if route_name == "proxy":
                        self._proxy_read_timeout_streak = 0
                        self._proxy_breaker_until = 0.0
                        self.last_proxy_error = ""
                return data, route_name
            except requests.exceptions.ReadTimeout as exc:
                last_exc = exc
                if route_name == "proxy" and mode == "auto":
                    err_s = f"{type(exc).__name__}: {str(exc)[:120]}"
                    should_warn = False
                    with self._lock:
                        self._proxy_read_timeout_streak += 1
                        self.last_proxy_error = err_s
                        streak = self._proxy_read_timeout_streak
                        if streak >= self.READ_TIMEOUT_TRIP_THRESHOLD:
                            already_tripped = time.time() < self._proxy_breaker_until
                            self._proxy_breaker_until = time.time() + self.PROXY_COOLDOWN_SEC
                            self._proxy_read_timeout_streak = 0
                            should_warn = not already_tripped
                    if should_warn:
                        log.warning("代理连续 %d 次读超时 (%s)，自动熔断 %.0fs 并切换直连", streak, err_s, self.PROXY_COOLDOWN_SEC)
                    else:
                        log.debug("代理单次读超时 (%d/%d): %s，本次临时降级直连", streak, self.READ_TIMEOUT_TRIP_THRESHOLD, err_s)
                    continue
                raise
            except (
                requests.exceptions.ProxyError,
                requests.exceptions.ConnectTimeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.SSLError,
            ) as exc:
                last_exc = exc
                if route_name == "proxy" and mode == "auto":
                    err_s = f"{type(exc).__name__}: {str(exc)[:120]}"
                    with self._lock:
                        already_tripped = time.time() < self._proxy_breaker_until
                        self._proxy_breaker_until = time.time() + self.PROXY_COOLDOWN_SEC
                        self._proxy_read_timeout_streak = 0
                        self.last_proxy_error = err_s
                    if not already_tripped:
                        log.warning("代理不可用 (%s)，自动熔断 %.0fs 并切换直连", err_s, self.PROXY_COOLDOWN_SEC)
                    continue
                raise
            except requests.exceptions.HTTPError:
                # HTTP 4xx/5xx（如 400/404/451）不是代理通道故障，不熔断健康代理
                raise

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("没有可用的网络路由")


class CryptoDataFeed:
    """24×7 多源加密行情客户端（Binance 集群主源 + Gate.io / HTX / Yahoo Finance 自动容错）。"""

    BINANCE_BASE = "https://api.binance.com"
    BINANCE_DATA_BASE = "https://data-api.binance.vision"
    BINANCE_ENDPOINTS: Tuple[Tuple[str, str], ...] = (
        ("binance_data", "https://data-api.binance.vision"),
        ("binance", "https://api.binance.com"),
        ("binance_api3", "https://api3.binance.com"),
    )
    GATE_BASE = "https://api.gateio.ws"
    HTX_BASE = "https://api.huobi.pro"
    YAHOO_BASE = "https://query1.finance.yahoo.com"

    def __init__(
        self,
        *,
        network_mode: str = "auto",
        proxy_provider: Optional[Callable[[], Dict[str, Any]]] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.router = AdaptiveRouteSession(
            network_mode=network_mode,
            proxy_provider=proxy_provider,
            session=session,
        )
        self.last_source: str = ""
        self.last_error: str = ""
        self.last_latency_ms: float = 0.0
        self.last_fetch_ts: float = 0.0

    def set_network_mode(self, mode: str) -> None:
        self.router.set_network_mode(mode)

    def reset_route_health(self) -> None:
        self.router.reset_route_health()

    def get_health_info(self) -> Dict[str, Any]:
        info = self.router.get_route_status()
        info.update({
            "last_source": self.last_source,
            "last_error": self.last_error,
            "last_latency_ms": round(self.last_latency_ms, 1),
            "last_fetch_ts": self.last_fetch_ts,
        })
        return info

    def _record_meta(self, source: str, latency_ms: float, error: str = "") -> None:
        self.last_source = source
        self.last_latency_ms = latency_ms
        self.last_error = error
        self.last_fetch_ts = time.time()

    def fetch_tickers_24h(self, symbols: Sequence[str]) -> Dict[str, Any]:
        """批量获取全池 24h 行情快照，返回含明确元数据的字典。"""
        syms = [str(s).strip().upper() for s in symbols if str(s).strip()]
        t0 = time.perf_counter()
        if not syms:
            return {
                "tickers": {},
                "source": "none",
                "route": self.router.last_route,
                "freshness": FRESH_ERROR,
                "latency_ms": 0.0,
                "error": "empty_symbols",
                "fetch_ts": time.time(),
            }

        # 1. Binance 官方集群（优先无地理限制的 data-api.binance.vision，单次 HTTP 请求拿全池）
        b_errs: List[str] = []
        b_candidates = [(n, u) for n, u in self.BINANCE_ENDPOINTS if not self.router.is_host_cooled(u)]
        if not b_candidates:
            b_candidates = [self.BINANCE_ENDPOINTS[0]]
        for src_name, base_url in b_candidates:
            try:
                payload, route = self.router.get_json(
                    f"{base_url}/api/v3/ticker/24hr",
                    params={"symbols": json.dumps(syms, separators=(",", ":"))},
                    timeout=(2.5, 8.0),
                )
                tickers: Dict[str, Dict[str, float]] = {}
                if isinstance(payload, list):
                    for item in payload:
                        sym = str(item.get("symbol", "")).upper()
                        px = float(item.get("lastPrice", 0.0) or 0.0)
                        if sym and px > 0.0 and math.isfinite(px):
                            tickers[sym] = {
                                "price": px,
                                "pct_24h": float(item.get("priceChangePercent", 0.0) or 0.0),
                                "high_24h": float(item.get("highPrice", px) or px),
                                "low_24h": float(item.get("lowPrice", px) or px),
                                "volume_24h": float(item.get("volume", 0.0) or 0.0),
                                "quote_vol_24h": float(item.get("quoteVolume", 0.0) or 0.0),
                            }
                if tickers:
                    self.router.mark_host_ok(base_url)
                    ms = (time.perf_counter() - t0) * 1000.0
                    self._record_meta(src_name, ms, "")
                    return {
                        "tickers": tickers,
                        "source": src_name,
                        "route": route,
                        "freshness": FRESH_LIVE,
                        "latency_ms": ms,
                        "error": "",
                        "fetch_ts": self.last_fetch_ts,
                    }
                b_errs.append(f"{src_name}: empty_response")
            except Exception as exc:
                self.router.mark_host_error(base_url, exc)
                b_errs.append(f"{src_name}: {type(exc).__name__}: {str(exc)[:100]}")
        err_b = "; ".join(b_errs)

        # 2. Gate.io 批量 tickers 兜底
        err_g = ""
        if not self.router.is_host_cooled(self.GATE_BASE):
            try:
                payload, route = self.router.get_json(
                    f"{self.GATE_BASE}/api/v4/spot/tickers",
                    timeout=(2.5, 8.0),
                )
                want_map = {_symbol_to_gate(s): s for s in syms}
                tickers = {}
                if isinstance(payload, list):
                    for item in payload:
                        pair = str(item.get("currency_pair", "")).upper()
                        sym = want_map.get(pair)
                        if not sym:
                            continue
                        px = float(item.get("last", 0.0) or 0.0)
                        if px > 0.0 and math.isfinite(px):
                            tickers[sym] = {
                                "price": px,
                                "pct_24h": float(item.get("change_percentage", 0.0) or 0.0),
                                "high_24h": float(item.get("high_24h", px) or px),
                                "low_24h": float(item.get("low_24h", px) or px),
                                "volume_24h": float(item.get("base_volume", 0.0) or 0.0),
                                "quote_vol_24h": float(item.get("quote_volume", 0.0) or 0.0),
                            }
                if tickers:
                    self.router.mark_host_ok(self.GATE_BASE)
                    ms = (time.perf_counter() - t0) * 1000.0
                    self._record_meta("gateio", ms, "")
                    return {
                        "tickers": tickers,
                        "source": "gateio",
                        "route": route,
                        "freshness": FRESH_LIVE,
                        "latency_ms": ms,
                        "error": "",
                        "fetch_ts": self.last_fetch_ts,
                    }
                err_g = "gateio: empty_response"
            except Exception as exc:
                self.router.mark_host_error(self.GATE_BASE, exc)
                err_g = f"gateio: {type(exc).__name__}: {str(exc)[:100]}"
        else:
            err_g = "gateio: cooled"

        # 3. HTX 批量 tickers 兜底
        err_h = ""
        if not self.router.is_host_cooled(self.HTX_BASE):
            try:
                payload, route = self.router.get_json(
                    f"{self.HTX_BASE}/market/tickers",
                    timeout=(2.5, 8.0),
                )
                want_htx = {_symbol_to_htx(s): s for s in syms}
                data_list = payload.get("data", []) if isinstance(payload, dict) else []
                tickers = {}
                for item in data_list:
                    hsym = str(item.get("symbol", "")).lower()
                    sym = want_htx.get(hsym)
                    if not sym:
                        continue
                    px = float(item.get("close", 0.0) or 0.0)
                    op = float(item.get("open", 0.0) or 0.0)
                    if px > 0.0 and math.isfinite(px):
                        pct_24h = ((px / op - 1.0) * 100.0) if op > 0.0 else 0.0
                        tickers[sym] = {
                            "price": px,
                            "pct_24h": pct_24h,
                            "high_24h": float(item.get("high", px) or px),
                            "low_24h": float(item.get("low", px) or px),
                            "volume_24h": float(item.get("amount", 0.0) or 0.0),
                            "quote_vol_24h": float(item.get("vol", 0.0) or 0.0),
                        }
                if tickers:
                    self.router.mark_host_ok(self.HTX_BASE)
                    ms = (time.perf_counter() - t0) * 1000.0
                    self._record_meta("htx", ms, "")
                    return {
                        "tickers": tickers,
                        "source": "htx",
                        "route": route,
                        "freshness": FRESH_LIVE,
                        "latency_ms": ms,
                        "error": "",
                        "fetch_ts": self.last_fetch_ts,
                    }
                err_h = "htx: empty_response"
            except Exception as exc:
                self.router.mark_host_error(self.HTX_BASE, exc)
                err_h = f"htx: {type(exc).__name__}: {str(exc)[:100]}"
        else:
            err_h = "htx: cooled"

        ms = (time.perf_counter() - t0) * 1000.0
        err_all = f"{err_b}; {err_g}; {err_h}"
        self._record_meta("none", ms, err_all)
        return {
            "tickers": {},
            "source": "none",
            "route": self.router.last_route,
            "freshness": FRESH_ERROR,
            "latency_ms": ms,
            "error": err_all,
            "fetch_ts": self.last_fetch_ts,
        }

    def fetch_klines(
        self,
        symbol: str,
        interval: str = "1m",
        *,
        start_sec: Optional[int] = None,
        end_sec: Optional[int] = None,
        limit: int = 1000,
        freshness_tag: str = FRESH_LIVE,
    ) -> Dict[str, Any]:
        """拉取指定币种 K 线（支持 1m/5m/15m/30m/1h/4h/1d/1w/1M 与 4 源自动容错）。"""
        sym = str(symbol or "").strip().upper()
        iv = normalize_interval(interval)
        step_sec = _INTERVAL_STEP_SEC.get(iv, 60)
        t0 = time.perf_counter()
        errors: List[str] = []

        # 1. Binance 官方集群主源（data-api.binance.vision -> api.binance.com -> api3.binance.com）
        try:
            bars, route, b_src = self._fetch_binance_klines(sym, iv, start_sec, end_sec, limit, step_sec)
            if len(bars) > 0:
                ms = (time.perf_counter() - t0) * 1000.0
                self._record_meta(b_src, ms, "")
                return {
                    "symbol": sym,
                    "interval": iv,
                    "bars": bars,
                    "source": b_src,
                    "route": route,
                    "freshness": freshness_tag,
                    "latency_ms": ms,
                    "error": "",
                    "fetch_ts": self.last_fetch_ts,
                }
            # 主源 HTTP 200 成功返回空数组且属于 <=2 天历史区间：确认该区间确无交易，不再穿透 Gate/HTX/Yahoo
            if (
                start_sec is not None
                and end_sec is not None
                and (int(end_sec) - int(start_sec)) <= 86400 * 2
            ):
                ms = (time.perf_counter() - t0) * 1000.0
                self._record_meta(b_src, ms, "")
                return {
                    "symbol": sym,
                    "interval": iv,
                    "bars": bars,
                    "source": b_src,
                    "route": route,
                    "freshness": freshness_tag,
                    "latency_ms": ms,
                    "error": "",
                    "fetch_ts": self.last_fetch_ts,
                }
        except Exception as exc:
            errors.append(f"binance:{type(exc).__name__}:{str(exc)[:80]}")

        # 2. Gate.io 备源
        if not self.router.is_host_cooled(self.GATE_BASE):
            try:
                bars, route = self._fetch_gate_klines(sym, iv, start_sec, end_sec, limit)
                if len(bars) > 0:
                    self.router.mark_host_ok(self.GATE_BASE)
                    ms = (time.perf_counter() - t0) * 1000.0
                    self._record_meta("gateio", ms, "")
                    return {
                        "symbol": sym,
                        "interval": iv,
                        "bars": bars,
                        "source": "gateio",
                        "route": route,
                        "freshness": freshness_tag,
                        "latency_ms": ms,
                        "error": "",
                        "fetch_ts": self.last_fetch_ts,
                    }
            except Exception as exc:
                self.router.mark_host_error(self.GATE_BASE, exc)
                errors.append(f"gateio:{type(exc).__name__}:{str(exc)[:80]}")

        # 3. HTX 备源
        if not self.router.is_host_cooled(self.HTX_BASE):
            try:
                bars, route = self._fetch_htx_klines(sym, iv, limit)
                if start_sec is not None:
                    bars = bars[bars["ts_sec"] >= int(start_sec)]
                if end_sec is not None:
                    bars = bars[bars["ts_sec"] <= int(end_sec)]
                if len(bars) > 0:
                    self.router.mark_host_ok(self.HTX_BASE)
                    ms = (time.perf_counter() - t0) * 1000.0
                    self._record_meta("htx", ms, "")
                    return {
                        "symbol": sym,
                        "interval": iv,
                        "bars": bars,
                        "source": "htx",
                        "route": route,
                        "freshness": freshness_tag,
                        "latency_ms": ms,
                        "error": "",
                        "fetch_ts": self.last_fetch_ts,
                    }
            except Exception as exc:
                self.router.mark_host_error(self.HTX_BASE, exc)
                errors.append(f"htx:{type(exc).__name__}:{str(exc)[:80]}")

        # 4. Yahoo Finance 备源（与 global_market_data.py 一致）
        if not self.router.is_host_cooled(self.YAHOO_BASE):
            try:
                bars, route = self._fetch_yahoo_klines(sym, iv, start_sec, end_sec)
                if len(bars) > 0:
                    self.router.mark_host_ok(self.YAHOO_BASE)
                    ms = (time.perf_counter() - t0) * 1000.0
                    self._record_meta("yahoo", ms, "")
                    return {
                        "symbol": sym,
                        "interval": iv,
                        "bars": bars,
                        "source": "yahoo",
                        "route": route,
                        "freshness": freshness_tag,
                        "latency_ms": ms,
                        "error": "",
                        "fetch_ts": self.last_fetch_ts,
                    }
            except Exception as exc:
                self.router.mark_host_error(self.YAHOO_BASE, exc)
                errors.append(f"yahoo:{type(exc).__name__}:{str(exc)[:80]}")

        ms = (time.perf_counter() - t0) * 1000.0
        err_txt = "; ".join(errors) if errors else "all_sources_empty"
        self._record_meta("none", ms, err_txt)
        return {
            "symbol": sym,
            "interval": iv,
            "bars": empty_bars(),
            "source": "none",
            "route": self.router.last_route,
            "freshness": FRESH_ERROR,
            "latency_ms": ms,
            "error": err_txt,
            "fetch_ts": self.last_fetch_ts,
        }

    def _fetch_binance_klines(
        self,
        symbol: str,
        interval: str,
        start_sec: Optional[int],
        end_sec: Optional[int],
        limit: int,
        step_sec: int,
    ) -> Tuple[np.ndarray, str, str]:
        candidates = [(n, u) for n, u in self.BINANCE_ENDPOINTS if not self.router.is_host_cooled(u)]
        if not candidates:
            candidates = [self.BINANCE_ENDPOINTS[0]]
        last_exc: Optional[Exception] = None

        for src_name, base_url in candidates:
            url = f"{base_url}/api/v3/klines"
            collected: List[Tuple[int, float, float, float, float, float, float]] = []
            route = self.router.last_route
            try:
                if start_sec is None:
                    params: Dict[str, Any] = {
                        "symbol": symbol,
                        "interval": interval,
                        "limit": max(1, min(1000, int(limit))),
                    }
                    if end_sec is not None:
                        params["endTime"] = int(end_sec) * 1000
                    raw, route = self.router.get_json(url, params=params, timeout=(2.5, 8.0))
                    if isinstance(raw, list):
                        for row in raw:
                            collected.append((
                                int(row[0]) // 1000,
                                float(row[1]), float(row[2]), float(row[3]), float(row[4]),
                                float(row[5]), float(row[7]),
                            ))
                else:
                    cur_ms = int(start_sec) * 1000
                    end_ms = int(end_sec) * 1000 if end_sec is not None else int(time.time() * 1000)
                    pages = 0
                    while cur_ms <= end_ms and pages < 12:
                        pages += 1
                        params = {
                            "symbol": symbol,
                            "interval": interval,
                            "startTime": cur_ms,
                            "endTime": end_ms,
                            "limit": 1000,
                        }
                        raw, route = self.router.get_json(url, params=params, timeout=(2.5, 8.0))
                        if not isinstance(raw, list) or not raw:
                            break
                        last_open_ms = cur_ms
                        for row in raw:
                            open_ms = int(row[0])
                            last_open_ms = max(last_open_ms, open_ms)
                            collected.append((
                                open_ms // 1000,
                                float(row[1]), float(row[2]), float(row[3]), float(row[4]),
                                float(row[5]), float(row[7]),
                            ))
                        if len(raw) < 1000:
                            break
                        next_ms = last_open_ms + step_sec * 1000
                        if next_ms <= cur_ms:
                            break
                        cur_ms = next_ms
                self.router.mark_host_ok(base_url)
                return normalize_bars(collected), route, src_name
            except Exception as exc:
                self.router.mark_host_error(base_url, exc)
                last_exc = exc
                continue

        if last_exc is not None:
            raise last_exc
        return empty_bars(), self.router.last_route, "binance"

    def _fetch_gate_klines(
        self,
        symbol: str,
        interval: str,
        start_sec: Optional[int],
        end_sec: Optional[int],
        limit: int,
    ) -> Tuple[np.ndarray, str]:
        gate_iv = _GATE_INTERVAL_MAP.get(interval, "1m")
        params: Dict[str, Any] = {
            "currency_pair": _symbol_to_gate(symbol),
            "interval": gate_iv,
            "limit": max(1, min(1000, int(limit))),
        }
        if start_sec is not None:
            params["from"] = int(start_sec)
        if end_sec is not None:
            params["to"] = int(end_sec)
        raw, route = self.router.get_json(
            f"{self.GATE_BASE}/api/v4/spot/candlesticks",
            params=params,
            timeout=(2.5, 8.0),
        )
        # Gate 返回格式: [ts, quote_vol, close, high, low, open, base_vol, is_closed]
        rows: List[Tuple[int, float, float, float, float, float, float]] = []
        if isinstance(raw, list):
            for r in raw:
                rows.append((
                    int(float(r[0])),
                    float(r[5]), float(r[3]), float(r[4]), float(r[2]),
                    float(r[6]), float(r[1]),
                ))
        return normalize_bars(rows), route

    def _fetch_htx_klines(
        self,
        symbol: str,
        interval: str,
        limit: int,
    ) -> Tuple[np.ndarray, str]:
        htx_iv = _HTX_INTERVAL_MAP.get(interval, "1min")
        params = {
            "symbol": _symbol_to_htx(symbol),
            "period": htx_iv,
            "size": max(1, min(2000, int(limit))),
        }
        raw, route = self.router.get_json(
            f"{self.HTX_BASE}/market/history/kline",
            params=params,
            timeout=(2.5, 8.0),
        )
        rows: List[Tuple[int, float, float, float, float, float, float]] = []
        data = raw.get("data", []) if isinstance(raw, dict) else []
        for r in data:
            rows.append((
                int(r["id"]),
                float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                float(r.get("amount", 0.0)), float(r.get("vol", 0.0)),
            ))
        return normalize_bars(rows), route

    def _fetch_yahoo_klines(
        self,
        symbol: str,
        interval: str,
        start_sec: Optional[int],
        end_sec: Optional[int],
    ) -> Tuple[np.ndarray, str]:
        yahoo_iv = _YAHOO_INTERVAL_MAP.get(interval)
        if not yahoo_iv:
            raise ValueError(f"yahoo unsupported interval: {interval}")
        yahoo_sym = _symbol_to_yahoo(symbol)
        params: Dict[str, Any] = {
            "interval": yahoo_iv,
        }
        if start_sec is not None:
            params["period1"] = int(start_sec)
            params["period2"] = int(end_sec if end_sec is not None else time.time())
        else:
            params["range"] = _YAHOO_DEFAULT_RANGE.get(interval, "1mo")
        raw, route = self.router.get_json(
            f"{self.YAHOO_BASE}/v8/finance/chart/{yahoo_sym}",
            params=params,
            timeout=(2.5, 8.0),
        )
        rows: List[Tuple[int, float, float, float, float, float, float]] = []
        res_list = ((raw or {}).get("chart") or {}).get("result") or []
        if res_list:
            res = res_list[0]
            ts_list = res.get("timestamp") or []
            q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
            os_ = q.get("open") or []
            hs_ = q.get("high") or []
            ls_ = q.get("low") or []
            cs_ = q.get("close") or []
            vs_ = q.get("volume") or []
            for i, ts in enumerate(ts_list):
                try:
                    c = cs_[i]
                    o = os_[i]
                    h = hs_[i]
                    l = ls_[i]
                    v = vs_[i] if i < len(vs_) and vs_[i] is not None else 0.0
                    if None in (ts, o, h, l, c):
                        continue
                    cf = float(c)
                    vf = float(v)
                    rows.append((int(ts), float(o), float(h), float(l), cf, vf, max(0.0, cf * vf)))
                except (TypeError, ValueError, IndexError):
                    continue
        return normalize_bars(rows), route
