# -*- coding: utf-8 -*-
"""
crypto_tide_v3/service.py
-------------------------
独立于 Qt UI 的 24×7 后台全自动运行引擎服务。

职责：
1. 纯 Python daemon 线程，完全独立于窗口显隐/磁吸/最小化状态；
2. 启动即加载磁盘 Zstd 列式缓存与模拟账户状态（零丢失断点续跑）；
3. 首次启动及断线/跨日缺口时自动并发回补 1d 与近 N 天 1m 数据并静默预热 V3 状态；
4. 按 `poll_interval_sec` 拉取全池最新 Ticker + 1m K线，步进 V3 引擎与模拟撮合机；
5. 按 `compress_interval_sec` 及每次成交后执行原子 Zstd 压缩持久化与过期分片清理；
6. 提供零阻塞线程安全只读快照 `get_ui_snapshot()` 供主看板与跟单策略视图实时消费。
"""

from __future__ import annotations

import atexit
import collections
import datetime
import logging
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

from crypto_tide_v3.config import (
    CryptoEngineConfig,
    DEFAULT_PINNED_SYMBOLS,
    _is_pytest,
    format_crypto_price,
    get_crypto_data_dir,
    get_local_tz_label,
    load_crypto_config,
    save_crypto_config,
)
from crypto_tide_v3.data_feed import CryptoDataFeed
from crypto_tide_v3.paper_trader import CryptoPaperTrader, analyze_audit_evolution, run_fast_v3_replay
from crypto_tide_v3.storage import CryptoDataStore, ts_to_utc_day
from crypto_tide_v3.v3_engine import CryptoTideV3Engine, build_crypto_chart_payload

log = logging.getLogger("crypto_tide_v3.service")


def _now_str() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


class CryptoAutoEngineService:
    """24×7 独立后台加密潮汐钟摆 V3 自动交易机服务。"""

    def __init__(
        self,
        *,
        data_dir: Optional[str | Path] = None,
        config: Optional[CryptoEngineConfig] = None,
        feed: Optional[CryptoDataFeed] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.data_dir = get_crypto_data_dir(data_dir)
        self.cfg = (config.normalized() if config is not None else load_crypto_config(self.data_dir))
        self.store = CryptoDataStore(self.data_dir)
        self.feed = feed or CryptoDataFeed(network_mode=self.cfg.network_mode)
        self.engine = CryptoTideV3Engine(self.cfg.symbols)
        self.trader = CryptoPaperTrader(self.cfg)
        self._on_log = on_log

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._backfill_requested = threading.Event()
        self._compress_requested = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._state_loaded = False

        self._logs: Deque[str] = collections.deque(maxlen=200)
        self._last_tickers: Dict[str, Dict[str, float]] = {}
        self._last_poll_ts: float = 0.0
        self._last_compress_ts: float = 0.0
        self._last_backfill_day: str = ""
        self._last_step_min_ts: int = 0
        self._last_replay_report: Dict[str, Any] = {}
        self._poll_error_count: int = 0
        self._status_text: str = "待启动"
        self._period_inflight: set[tuple[str, str]] = set()
        self._period_last_fetch: Dict[tuple[str, str], float] = {}
        self._persist_lock = threading.RLock()
        self._evolution_cache: Dict[str, Any] = {}
        self._evolution_cache_ts: float = 0.0

        if not _is_pytest():
            ref = weakref.ref(self)

            def _atexit_flush() -> None:
                obj = ref()
                if obj is not None:
                    try:
                        obj.flush_now(force=False)
                    except Exception:
                        pass

            atexit.register(_atexit_flush)

    def _log(self, msg: str) -> None:
        line = f"[{_now_str()}] {msg}"
        with self._lock:
            self._logs.append(line)
        log.info(msg)
        if self._on_log is not None:
            try:
                self._on_log(line)
            except Exception:
                pass

    def load_persisted_state(self) -> Dict[str, Any]:
        """从磁盘加载已压缩 K 线缓存与模拟账户状态（幂等）。"""
        with self._lock:
            if self._state_loaded:
                return {"already_loaded": True}
            stats = self.store.load_all(lookback_1m_days=max(10, self.cfg.backfill_1m_days + 2))
            st = self.store.load_engine_state()
            if st:
                trader_st = st.get("trader")
                if isinstance(trader_st, dict):
                    self.trader.load_state_dict(trader_st)
                self._last_step_min_ts = int(st.get("last_step_min_ts", 0) or 0)
                self._last_replay_report = st.get("last_replay_report") or {}
            self._state_loaded = True
            self._log(
                f"已加载本地缓存: 日线{stats['loaded_1d_syms']}币, 1m分片{stats['loaded_1m_days']}天, "
                f"持仓{len(self.trader.positions)}只, 净值{self.trader.equity:.2f}"
            )
            # 加载后立即用本地缓存静默预热 V3 帧（纯内存 < 200ms），杜绝二次启动开窗空白
            try:
                self._warmup_engine_from_store()
            except Exception as exc:
                self._log(f"本地预热异常: {exc}")
            return stats

    def is_running(self) -> bool:
        return bool(self._running and self._thread is not None and self._thread.is_alive())

    def start(self) -> None:
        with self._lock:
            if self.is_running():
                return
            self.load_persisted_state()
            self._stop_event.clear()
            self._running = True
            self._status_text = "运行中"
            self._thread = threading.Thread(
                target=self._run_loop,
                name="CryptoTideV3AutoService",
                daemon=True,
            )
            self._thread.start()
        self._log(
            f"24×7 后台交易机已启动 | 策略={self.cfg.strategy_variant} | "
            f"轮询={self.cfg.poll_interval_sec}s | 压缩={self.cfg.compress_interval_sec}s | "
            f"网络={self.cfg.network_mode}"
        )

    def stop(self, *, flush: bool = True, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)
        with self._lock:
            self._running = False
            self._status_text = "已停止"
        if flush:
            try:
                self._persist_all(force=False)
            except Exception as exc:
                self._log(f"退出持久化异常: {exc}")
        self._log("24×7 后台交易机已安全停止")

    def update_config(self, new_cfg: CryptoEngineConfig, *, save: bool = True) -> None:
        cfg_n = new_cfg.normalized()
        with self._lock:
            self.cfg = cfg_n
            self.trader.update_config(cfg_n)
            self.feed.set_network_mode(cfg_n.network_mode)
            if save:
                save_crypto_config(cfg_n, self.data_dir)
        self._wake_event.set()
        self._log(
            f"配置已热更新: 自动交易={'开' if cfg_n.auto_trade_enabled else '关'} | "
            f"策略={cfg_n.strategy_variant} | 网络={cfg_n.network_mode}"
        )

    def request_backfill(self) -> None:
        self._backfill_requested.set()
        self._wake_event.set()

    def request_compress(self) -> None:
        self._compress_requested.set()
        self._wake_event.set()

    def reset_proxy_route(self) -> None:
        self.feed.reset_route_health()
        self._log("已重置代理熔断状态，下次请求将重新探测全局代理")

    def toggle_pinned_symbol(self, symbol: str, *, move_top: bool = False) -> List[str]:
        """切换币种优先关注置顶状态（move_top=True 时置顶至首位）并持久化。"""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return list(self.cfg.pinned_symbols)
        with self._lock:
            pins = list(self.cfg.pinned_symbols)
            if move_top:
                if sym in pins:
                    pins.remove(sym)
                pins.insert(0, sym)
                msg = f"已置顶至首位: {sym}"
            elif sym in pins:
                pins.remove(sym)
                msg = f"已取消优先关注: {sym}"
            else:
                pins.insert(0, sym)
                msg = f"已加入优先关注: {sym}"
            new_cfg = CryptoEngineConfig.from_dict({**self.cfg.to_dict(), "pinned_symbols": pins})
            self.cfg = new_cfg
            self.trader.update_config(new_cfg)
            save_crypto_config(new_cfg, self.data_dir)
        self._log(msg)
        return list(new_cfg.pinned_symbols)

    def reset_pinned_symbols(self) -> List[str]:
        """恢复默认优先关注列表 (BTC/ETH/SOL/BNB) 并持久化。"""
        with self._lock:
            new_cfg = CryptoEngineConfig.from_dict({
                **self.cfg.to_dict(),
                "pinned_symbols": list(DEFAULT_PINNED_SYMBOLS),
            })
            self.cfg = new_cfg
            self.trader.update_config(new_cfg)
            save_crypto_config(new_cfg, self.data_dir)
        self._log(f"已恢复默认优先关注: {','.join(DEFAULT_PINNED_SYMBOLS)}")
        return list(new_cfg.pinned_symbols)

    def flush_now(self, *, force: bool = False) -> Dict[str, Any]:
        """线程安全立即原子 Zstd 落盘当前所有脏分片与模拟账户状态。"""
        with self._persist_lock:
            return self._persist_all(force=force)

    def _persist_all(self, *, force: bool = False) -> Dict[str, Any]:
        with self._persist_lock:
            z_lvl = int(self.cfg.zstd_level)
            c_res = self.store.flush_compressed(force=force, level=z_lvl)
            tier_res = self.store.tier_compact_1m_to_15m(hot_1m_days=self.cfg.hot_1m_days, level=z_lvl)
            pruned = self.store.prune_old_shards(self.cfg.retention_days)
            state = {
                "saved_ts": time.time(),
                "last_step_min_ts": self._last_step_min_ts,
                "trader": self.trader.to_state_dict(),
                "last_replay_report": self._last_replay_report,
            }
            st_bytes = self.store.save_engine_state(state)
            self._last_compress_ts = time.time()
        archived = int(tier_res.get("archived_days", 0))
        if c_res["files_written"] > 0 or archived > 0 or pruned > 0 or force:
            self._log(
                f"CTV4+Zstd(L{z_lvl})压缩完成: 写入{c_res['files_written']}分片 | "
                f"原始{c_res['raw_bytes']/1024:.1f}KB→磁盘{c_res['compressed_bytes']/1024:.1f}KB "
                f"(总压缩比{c_res['compression_ratio']:.1f}x) | 状态{st_bytes/1024:.1f}KB | "
                f"冷热归档{archived}天(释{tier_res.get('freed_kb', 0.0):.1f}KB) | 清理旧分片{pruned}"
            )
        return {**c_res, "archived_days": archived, "pruned_shards": pruned, "state_bytes": st_bytes}

    def _warmup_engine_from_store(self) -> None:
        """使用本地近 2 日 1m + 1d 数据静默预热 V3 引擎状态（不重复触发历史模拟单）。"""
        self.engine.reset_all()
        today_utc = ts_to_utc_day(int(time.time()))
        avail = self.store.list_available_1m_days()
        if not avail:
            return
        # 取今日及前一日做预热以建齐 30m 排位与蓄势池
        warm_days = [d for d in avail if d <= today_utc][-2:]
        all_1d = self.store.get_all_1d_bars()
        by_ts: Dict[int, Dict[str, Dict[str, float]]] = {}
        for d in warm_days:
            snap = self.store.get_day_1m_snapshot(d)
            for sym in self.cfg.symbols:
                arr = snap.get(sym)
                if arr is None or len(arr) == 0:
                    continue
                for r in arr:
                    ts_i = int(r["ts_sec"])
                    by_ts.setdefault(ts_i, {})[sym] = {
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                        "volume": float(r["volume"]),
                        "quote_vol": float(r["quote_vol"]),
                    }
        sorted_ts = sorted(by_ts.keys())
        if not sorted_ts:
            return
        # 只保留最多最近 600 分钟快速预热（< 300ms）
        if len(sorted_ts) > 600:
            sorted_ts = sorted_ts[-600:]
        for ts_i in sorted_ts:
            self.engine.step_minute(ts_i, by_ts[ts_i], daily_bars_by_sym=all_1d, is_warmup=True)
        self._last_step_min_ts = sorted_ts[-1]
        self._log(f"V3 引擎静默预热完成: {len(sorted_ts)} 分钟槽 | 蓄势池={len(self.engine.pool.entries)}只")

    def _poll_live_once(self) -> Dict[str, Any]:
        """拉取一轮全池实时 Ticker + 最新 1m bars 并步进 V3 引擎与模拟交易机。"""
        now_sec = time.time()
        cur_min_ts = (int(now_sec) // 60) * 60
        t_res = self.feed.fetch_tickers_24h(self.cfg.symbols)
        tickers = t_res.get("tickers") or {}
        if not tickers:
            self._poll_error_count += 1
            return {"ok": False, "error": t_res.get("error", "no_tickers")}

        with self._lock:
            self._last_tickers = tickers
            self._last_poll_ts = now_sec
            self._poll_error_count = 0

        # 跨源符号污染自愈：若实时价相对本地缓存 1d 末价偏离 >5 倍（如 Yahoo TON 错映），自动清缓存并触发重拉
        outlier_syms: List[str] = []
        for sym, tk in tickers.items():
            live_px = float(tk.get("price", 0.0) or 0.0)
            if live_px <= 0.0:
                continue
            d1_arr = self.store.get_1d_bars(sym)
            if len(d1_arr) > 0:
                cached_px = float(d1_arr["close"][-1])
                if cached_px > 0.0:
                    ratio = live_px / cached_px
                    if ratio > 5.0 or ratio < 0.2:
                        self.store.purge_symbol_data(sym)
                        outlier_syms.append(sym)
        if outlier_syms:
            self._log(f"检测到跨源价格离群(>5x)，已清除污染缓存并触发重拉: {','.join(outlier_syms)}")
            self._backfill_requested.set()

        # 并发拉取各币种最近 3 根 1m bar，确保量额与 OHLC 精确
        bars_by_ts: Dict[int, Dict[str, Dict[str, float]]] = {}
        new_kline_ok = 0

        def _fetch_tail(sym: str):
            if self._stop_event.is_set():
                return sym, None
            r = self.feed.fetch_klines(sym, "1m", limit=3)
            return sym, r.get("bars")

        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(_fetch_tail, s) for s in self.cfg.symbols]
            for fut in as_completed(futs):
                if self._stop_event.is_set():
                    break
                try:
                    sym, arr = fut.result()
                    if arr is not None and len(arr) > 0:
                        self.store.upsert_1m_bars(sym, arr)
                        new_kline_ok += 1
                        last_r = arr[-1]
                        ts_r = int(last_r["ts_sec"])
                        bars_by_ts.setdefault(ts_r, {})[sym] = {
                            "open": float(last_r["open"]),
                            "high": float(last_r["high"]),
                            "low": float(last_r["low"]),
                            "close": float(last_r["close"]),
                            "volume": float(last_r["volume"]),
                            "quote_vol": float(last_r["quote_vol"]),
                        }
                except Exception:
                    continue

        # 用最新 Ticker 价兜底覆盖当前分钟槽 close，保证持仓净值实时跳动
        step_ts = max(bars_by_ts.keys()) if bars_by_ts else cur_min_ts
        frame_bars = dict(bars_by_ts.get(step_ts, {}))
        for sym, tk in tickers.items():
            px = float(tk.get("price", 0.0) or 0.0)
            if px <= 0.0:
                continue
            if sym in frame_bars:
                frame_bars[sym]["close"] = px
                frame_bars[sym]["high"] = max(frame_bars[sym]["high"], px)
                frame_bars[sym]["low"] = min(frame_bars[sym]["low"], px)
            else:
                frame_bars[sym] = {
                    "open": px, "high": px, "low": px, "close": px,
                    "volume": 0.0, "quote_vol": 0.0,
                }

        # 检测是否出现大缺口（> 5 分钟跳变且距上次补洞超 120s），避免刚补完洞 1 秒又重入回补
        if (
            self._last_step_min_ts > 0
            and (step_ts - self._last_step_min_ts) > 300
            and (time.time() - self.store.last_backfill_ts) > 120.0
        ):
            self._log(f"检测到分钟缺口 {(step_ts - self._last_step_min_ts)//60}m，已触发自动对齐回补")
            self._backfill_requested.set()

        all_1d = self.store.get_all_1d_bars()
        frame = self.engine.step_minute(step_ts, frame_bars, daily_bars_by_sym=all_1d, is_warmup=False)
        near_misses: List[Dict[str, Any]] = []
        events = self.trader.on_frame(frame, near_miss_out=near_misses)
        self._last_step_min_ts = max(self._last_step_min_ts, step_ts)

        for nm in near_misses:
            self.store.append_audit_record(nm)

        if events:
            for ev in events:
                self.store.append_audit_record(ev)
                side_cn = "买入" if ev.get("side") == "BUY" else "卖出"
                self._log(
                    f"[自动模拟{side_cn}] {ev.get('symbol')} @ {format_crypto_price(ev.get('price', 0))} "
                    f"| {ev.get('rule_id')} | {ev.get('reason', '')[:60]}"
                )
            self._evolution_cache_ts = 0.0
            self._compress_requested.set()

        return {"ok": True, "source": t_res.get("source"), "route": t_res.get("route"), "kline_ok": new_kline_ok, "events": len(events)}

    def _should_sleep_low_power(self) -> bool:
        if not bool(getattr(self.cfg, "follow_power_plan", True)):
            return False
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            return bool(_pmb_is_low())
        except Exception:
            return False

    def set_follow_power_plan(self, enabled: bool) -> None:
        from dataclasses import replace
        self.update_config(replace(self.cfg, follow_power_plan=bool(enabled)), save=True)

    def _run_loop(self) -> None:
        # 0. 若启动时已处于低功耗休眠期且启用了遵循电源计划：仅热载本地缓存，不发起网络拉流与回补
        if self._should_sleep_low_power():
            try:
                self._warmup_engine_from_store()
            except Exception:
                pass
            with self._lock:
                self._status_text = "🌙 低功耗休眠（遵循管理器电源计划）"
            self._log("当前处于低功耗时段，加密潮汐V3已进入休眠（0 网络/0 写盘）")
        else:
            # 1. 启动优先拉取一轮最新实时价格（立即刷新 UI），再执行轻量化缺口对齐回补
            try:
                with self._lock:
                    self._status_text = "拉取最新行情中..."
                p0 = self._poll_live_once()
                if p0.get("ok"):
                    self._log(f"首帧实时行情就绪: {p0.get('source')}/{p0.get('route')} · K线{p0.get('kline_ok')}币")
                else:
                    self._log(f"首帧行情异常: {str(p0.get('error', ''))[:100]}")
            except Exception as exc:
                self._log(f"首帧拉取异常: {exc}")

            try:
                with self._lock:
                    self._status_text = "启动回补对齐中..."
                res = self.store.backfill_gaps(
                    self.feed,
                    self.cfg.symbols,
                    lookback_days=self.cfg.backfill_1m_days,
                    lookback_1d_days=self.cfg.backfill_1d_days,
                    max_workers=6,
                    stop_event=self._stop_event,
                )
                self._last_backfill_day = ts_to_utc_day(int(time.time()))
                self._log(res["summary"])
                if not self._stop_event.is_set():
                    if res.get("filled_1m_bars", 0) > 0 or self.engine.last_frame is None:
                        self._warmup_engine_from_store()
                    self._persist_all(force=False)
            except Exception as exc:
                self._log(f"启动回补异常: {exc}")

        self._last_compress_ts = time.time()

        # 2. 24×7 主循环（开启 follow_power_plan 时在低功耗期自动进入 60s 零网络零写盘休眠）
        while not self._stop_event.is_set():
            if self._should_sleep_low_power():
                with self._lock:
                    self._status_text = "🌙 低功耗休眠（遵循管理器电源计划）"
                self._wake_event.wait(timeout=60.0)
                self._wake_event.clear()
                continue
            cycle_t0 = time.time()
            try:
                today_utc = ts_to_utc_day(int(cycle_t0))
                if self._backfill_requested.is_set() or (today_utc != self._last_backfill_day):
                    self._backfill_requested.clear()
                    with self._lock:
                        self._status_text = "自动回补对齐中..."
                    bf = self.store.backfill_gaps(
                        self.feed,
                        self.cfg.symbols,
                        lookback_days=self.cfg.backfill_1m_days,
                        lookback_1d_days=self.cfg.backfill_1d_days,
                        max_workers=6,
                        stop_event=self._stop_event,
                    )
                    self._last_backfill_day = today_utc
                    self._log(bf["summary"])

                with self._lock:
                    self._status_text = "24×7 运行中"
                p_res = self._poll_live_once()
                if not p_res.get("ok"):
                    self._log(f"行情拉取异常: {str(p_res.get('error', ''))[:100]}")

                due_compress = (time.time() - self._last_compress_ts) >= self.cfg.compress_interval_sec
                if self._compress_requested.is_set() or due_compress:
                    self._compress_requested.clear()
                    self._persist_all(force=False)
            except Exception as exc:
                self._log(f"后台主循环异常: {type(exc).__name__}: {exc}")

            elapsed = time.time() - cycle_t0
            wait_sec = max(1.0, float(self.cfg.poll_interval_sec) - elapsed)
            self._wake_event.wait(timeout=wait_sec)
            self._wake_event.clear()

    def run_replay_now(self, *, days: int = 3) -> Dict[str, Any]:
        """基于本地已持久化数据执行快速 V3 多变体消融回放。"""
        self._log(f"开始执行快速 V3 历史消融回放 (近 {days} 天)...")
        report = run_fast_v3_replay(self.store, self.cfg.symbols, days=days, base_config=self.cfg)
        with self._lock:
            self._last_replay_report = report
        self._log(
            f"回放完成: {len(report.get('days', []))}天 / {report.get('frames_processed', 0)}帧 / "
            f"{report.get('elapsed_ms', 0):.0f}ms"
        )
        return report

    def ensure_symbol_period_async(
        self,
        symbol: str,
        period_mode: str,
        on_ready: Optional[Callable[[str, str], None]] = None,
    ) -> bool:
        """
        非阻塞异步补齐 10d/20d 分时 (15m) 或多周期 K 线 (15m/1h/4h/1d/1w/1M)。
        自动去重并发请求并按周期 TTL 节流，绝不阻塞 UI 主线程。
        """
        sym = str(symbol or "").strip().upper()
        mode = str(period_mode or "3d").strip()
        if not sym or mode in ("1d", "3d", "5d"):
            return False

        fetch_spec: Dict[str, tuple[str, int, int, float]] = {
            # mode: (interval, start_lookback_days, limit, ttl_sec)
            "10d": ("15m", 11, 1000, 300.0),
            "20d": ("15m", 21, 1000, 300.0),
            "15m": ("15m", 21, 1000, 300.0),
            "1h": ("1h", 30, 500, 600.0),
            "4h": ("4h", 90, 500, 1200.0),
            "day": ("1d", 365, 365, 3600.0),
            "week": ("1w", 365 * 5, 260, 3600.0 * 4),
            "month": ("1M", 365 * 10, 120, 3600.0 * 8),
        }
        spec = fetch_spec.get(mode)
        if not spec:
            return False
        iv, lookback_days, limit, ttl_sec = spec
        key = (sym, iv)
        now = time.time()
        with self._lock:
            if key in self._period_inflight:
                return False
            last_t = self._period_last_fetch.get(key, 0.0)
            existing = self.store.get_interval_bars(iv, sym)
            if mode in ("10d", "20d"):
                req_days = 9 if mode == "10d" else 19
                cov_days = len({ts_to_utc_day(int(ts)) for ts in existing["ts_sec"]}) if len(existing) > 0 else 0
                enough = cov_days >= req_days
            else:
                min_ok = 60 if iv in ("15m", "1h", "4h") else (20 if iv == "1d" else (12 if iv == "1w" else 6))
                enough = len(existing) >= min_ok
            if enough and (now - last_t) < ttl_sec:
                return False
            self._period_inflight.add(key)

        def _worker() -> None:
            ok = False
            try:
                now_f = time.time()
                start_s = int(now_f - lookback_days * 86400) if iv in ("15m", "1h", "4h") else None
                res = self.feed.fetch_klines(sym, iv, start_sec=start_s, end_sec=int(now_f), limit=limit)
                bars = res.get("bars")
                if bars is not None and len(bars) > 0:
                    self.store.upsert_interval_bars(iv, sym, bars)
                    with self._lock:
                        self._period_last_fetch[key] = time.time()
                    ok = True
            except Exception as exc:
                self._log(f"异步拉取 {sym} [{iv}] 失败: {exc}")
            finally:
                with self._lock:
                    self._period_inflight.discard(key)
            if ok and on_ready is not None:
                try:
                    on_ready(sym, mode)
                except Exception:
                    pass

        threading.Thread(target=_worker, name=f"CryptoPeriod_{sym}_{iv}", daemon=True).start()
        return True

    def get_chart_payload(self, symbol: str, period_mode: str = "3d") -> Dict[str, Any]:
        sym = str(symbol or "").strip().upper()
        frame = self.engine.last_frame
        st = frame.symbol_states.get(sym) if frame else None
        pos = self.trader.positions.get(sym)
        trades = [t.to_dict() for t in self.trader.trades if t.symbol == sym][-100:]
        return build_crypto_chart_payload(
            sym,
            self.store,
            st,
            cost_price=pos.entry_price if pos else 0.0,
            stop_price=pos.stop_price if pos else 0.0,
            trades=trades,
            period_mode=period_mode,
        )

    def get_evolution_summary(self, *, force: bool = False) -> Dict[str, Any]:
        """缓存 60s 的审计日志自动迭代归因摘要，避免 UI 高频读盘。"""
        now = time.time()
        if not force and self._evolution_cache and (now - self._evolution_cache_ts) < 60.0:
            return dict(self._evolution_cache)
        try:
            recs = self.store.load_audit_records(max_files=3, max_records=5000)
            summary = analyze_audit_evolution(recs)
        except Exception as exc:
            summary = {"suggestions": [f"审计归因暂不可用: {exc}"], "total_closed_waves": 0, "near_miss_count": 0}
        self._evolution_cache = summary
        self._evolution_cache_ts = now
        return dict(summary)

    def get_ui_snapshot(self) -> Dict[str, Any]:
        """返回供 Qt UI 零阻塞读取的只读快照。"""
        frame = self.engine.last_frame
        diag = self.trader.compute_diagnostics()
        st_stats = self.store.get_storage_stats()
        health = self.feed.get_health_info()

        radar_rows: List[Dict[str, Any]] = []
        btc_px_txt = "--"
        if frame is not None:
            for st in frame.symbol_states.values():
                row = st.to_ui_row()
                tk = self._last_tickers.get(st.symbol)
                if tk:
                    row["pct_24h"] = round(float(tk.get("pct_24h", 0.0)), 2)
                else:
                    row["pct_24h"] = round(st.day_pct, 2)
                radar_rows.append(row)
                if st.symbol == "BTCUSDT" and st.price > 0:
                    btc_px_txt = format_crypto_price(st.price)
            radar_rows.sort(key=lambda x: (len(x["triggered_variants"]) > 0, x["horse_race_score"]), reverse=True)
        elif self._last_tickers:
            btc_tk = self._last_tickers.get("BTCUSDT")
            if btc_tk:
                btc_px_txt = format_crypto_price(btc_tk.get("price", 0.0))

        with self._lock:
            positions = [p.to_dict() for p in self.trader.positions.values()]
            trades = [t.to_dict() for t in reversed(self.trader.trades[-200:])]
            logs = list(self._logs)[-80:]
            replay = dict(self._last_replay_report)
            status_text = self._status_text

        return {
            "running": self.is_running(),
            "status_text": status_text,
            "config": self.cfg.to_dict(),
            "btc_price_text": btc_px_txt,
            "frame_meta": {
                "utc_day": frame.utc_day if frame else "",
                "hhmm_str": frame.hhmm_str if frame else "--:--",
                "local_hhmm_str": frame.local_hhmm_str if frame else "--:--",
                "tz_label": get_local_tz_label(),
                "wave_phase": frame.wave_phase if frame else "",
                "wave_label": frame.wave_label if frame else "等待数据",
                "mkt_up_ratio": round(frame.mkt_up_ratio, 1) if frame else 50.0,
                "mkt_avg_dp": round(frame.mkt_avg_dp, 2) if frame else 0.0,
                "mkt_med_dp": round(frame.mkt_med_dp, 2) if frame else 0.0,
                "mkt_water_vr": round(frame.mkt_water_vr, 2) if frame else 1.0,
                "mkt_water_accel": round(frame.mkt_water_accel, 2) if frame else 0.0,
                "sector_summaries": list(frame.sector_summaries) if frame else [],
                "ecology_events": list(frame.ecology_events) if frame else [],
            },
            "radar_rows": radar_rows,
            "positions": positions,
            "trades": trades,
            "diagnostics": diag,
            "evolution": self.get_evolution_summary(),
            "storage": st_stats,
            "network": health,
            "replay": replay,
            "logs": logs,
        }
