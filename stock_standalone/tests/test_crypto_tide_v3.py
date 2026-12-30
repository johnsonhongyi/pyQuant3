# -*- coding: utf-8 -*-
"""
tests/test_crypto_tide_v3.py
----------------------------
独立 24×7 数字货币潮汐钟摆 V3 全自动模拟交易与诊断系统测试套件。

覆盖：
1. 严格因果未来函数 Bit-Exact 单测（篡改 cutoff 之后所有价格×9.9、量×99，截断前逐位相等）；
2. 列式 CTV3 + Zstd 压缩持久化往返精度、压缩比、缺口检测与自动对齐回补、过期分片清理；
3. 自动模拟交易状态机闭环：开仓扣费/滑点、TP1 减半+上移保本、赛马领跑护盾、硬止损最高优先级、持久化无损恢复；
4. 快速多变体 V3 历史消融回放；
5. 网络智能路由：模拟代理 ProxyError 后自动熔断并无缝切换直连；
6. PyQt6 offscreen UI 测试：主看板实例化、双击雷达表行打开跟单策略视图、多周期切换渲染、隐藏后后台服务持续运行。
"""

from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pytest
import requests

from crypto_tide_v3.config import (
    CryptoEngineConfig,
    format_crypto_price,
    load_crypto_config,
    save_crypto_config,
)
from crypto_tide_v3.data_feed import (
    AdaptiveRouteSession,
    BAR_DTYPE,
    CryptoDataFeed,
    normalize_bars,
)
from crypto_tide_v3.paper_trader import CryptoPaperTrader, run_fast_v3_replay
from crypto_tide_v3.service import CryptoAutoEngineService
from crypto_tide_v3.storage import (
    CryptoDataStore,
    decode_bars_columnar,
    encode_bars_columnar,
    ts_to_utc_day,
)
from crypto_tide_v3.v3_engine import (
    CryptoTideV3Engine,
    build_crypto_chart_payload,
    build_crypto_daily_position_matrix,
)

TEST_SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT", "OPUSDT", "DOGEUSDT"]


def _make_synthetic_1d(symbols: List[str], days: int = 40, end_day: str = "2026-12-26") -> Dict[str, np.ndarray]:
    end_dt = datetime.datetime.strptime(end_day, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    out: Dict[str, np.ndarray] = {}
    rng = np.random.default_rng(42)
    for si, sym in enumerate(symbols):
        base_px = 50000.0 if sym == "BTCUSDT" else (2500.0 if sym == "ETHUSDT" else 10.0 * (si + 1))
        rows = []
        px = base_px
        for d_off in range(days - 1, -1, -1):
            dt = end_dt - datetime.timedelta(days=d_off)
            ts = int(dt.timestamp())
            if sym == "BTCUSDT" and 5 <= d_off <= 18:
                # 制造前期异动 + 近5日窄幅缩量平台
                pct = 0.03 if d_off == 14 else rng.uniform(-0.006, 0.008)
                vol = 3000.0 if d_off > 5 else 600.0
            else:
                pct = rng.uniform(-0.02, 0.022)
                vol = float(rng.uniform(500.0, 2000.0))
            o = px
            c = max(0.01, px * (1.0 + pct))
            h = max(o, c) * 1.01
            l = min(o, c) * 0.99
            rows.append((ts, o, h, l, c, vol, c * vol))
            px = c
        out[sym] = normalize_bars(rows, now_sec=end_dt.timestamp() + 86400 * 5)
    return out


def _make_synthetic_1m_day(symbols: List[str], utc_day: str, minutes: int = 90) -> List[Dict[str, Any]]:
    dt0 = datetime.datetime.strptime(utc_day, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    base_ts = int(dt0.timestamp())
    frames: List[Dict[str, Any]] = []
    rng = np.random.default_rng(7)
    prices = {s: (50000.0 if s == "BTCUSDT" else (2500.0 if s == "ETHUSDT" else 20.0 + i * 5.0)) for i, s in enumerate(symbols)}
    for m in range(minutes):
        ts = base_ts + m * 60
        row_map = {}
        for s in symbols:
            drift = 0.0012 if s == "BTCUSDT" and m > 20 else float(rng.uniform(-0.002, 0.0021))
            o = prices[s]
            c = max(0.01, o * (1.0 + drift))
            h = max(o, c) * 1.0015
            l = min(o, c) * 0.9985
            v = float(120.0 if (s == "BTCUSDT" and m > 20) else rng.uniform(20.0, 80.0))
            prices[s] = c
            row_map[s] = {"open": o, "high": h, "low": l, "close": c, "volume": v, "quote_vol": c * v}
        frames.append({"ts_sec": ts, "bars": row_map})
    return frames


def test_config_roundtrip_and_price_format(tmp_path: Path):
    cfg = CryptoEngineConfig(symbols=["btcusdt", "ethusdt"], poll_interval_sec=15, strategy_variant="V7_RACE_KINETIC")
    save_crypto_config(cfg, tmp_path)
    loaded = load_crypto_config(tmp_path)
    assert loaded.symbols == ["BTCUSDT", "ETHUSDT"]
    assert loaded.poll_interval_sec == 15
    assert loaded.strategy_variant == "V7_RACE_KINETIC"

    assert format_crypto_price(88420.123) == "88420.12"
    assert format_crypto_price(150.4567) == "150.457"
    assert format_crypto_price(1.23456) == "1.2346"
    assert format_crypto_price(0.00001234) == "0.00001234"


def test_future_poison_bit_exact_causality():
    """篡改 cutoff 之后的所有 1m 和 >=asof 的 1d 数据，截断前输出必须逐位完全相等。"""
    d1_clean = _make_synthetic_1d(TEST_SYMS, days=35, end_day="2026-12-26")
    d1_poison = {k: v.copy() for k, v in d1_clean.items()}
    # 污染 2026-12-26 及以后日线
    for sym, arr in d1_poison.items():
        for i in range(len(arr)):
            if ts_to_utc_day(int(arr[i]["ts_sec"])) >= "2026-12-26":
                arr[i]["open"] *= 9.9
                arr[i]["high"] *= 9.9
                arr[i]["low"] *= 9.9
                arr[i]["close"] *= 9.9
                arr[i]["volume"] *= 99.0
                arr[i]["quote_vol"] *= 99.0

    dpm_a = build_crypto_daily_position_matrix(TEST_SYMS, "2026-12-26", d1_clean)
    dpm_b = build_crypto_daily_position_matrix(TEST_SYMS, "2026-12-26", d1_poison)
    np.testing.assert_array_equal(dpm_a.ma20_prev, dpm_b.ma20_prev)
    np.testing.assert_array_equal(dpm_a.hist_pv_19, dpm_b.hist_pv_19)
    np.testing.assert_array_equal(dpm_a.entry_gate_ok, dpm_b.entry_gate_ok)
    np.testing.assert_array_equal(dpm_a.trigger_break_px, dpm_b.trigger_break_px)

    frames = _make_synthetic_1m_day(TEST_SYMS, "2026-12-26", minutes=80)
    cutoff_idx = 45

    eng_a = CryptoTideV3Engine(TEST_SYMS)
    eng_b = CryptoTideV3Engine(TEST_SYMS)
    tr_a = CryptoPaperTrader(CryptoEngineConfig(symbols=TEST_SYMS))
    tr_b = CryptoPaperTrader(CryptoEngineConfig(symbols=TEST_SYMS))

    snaps_a = []
    snaps_b = []
    for i, fr in enumerate(frames):
        if i <= cutoff_idx:
            fa = eng_a.step_minute(fr["ts_sec"], fr["bars"], daily_bars_by_sym=d1_clean)
            tr_a.on_frame(fa)
            snaps_a.append((fa.wave_phase, fa.mkt_water_vr, {k: (v.price, v.vwap, v.horse_race_score, v.rank_vb_pct, v.kinetic_state) for k, v in fa.symbol_states.items()}, tr_a.equity))
        # 对 b 传入污染后的未来帧
        bars_b = fr["bars"]
        if i > cutoff_idx:
            bars_b = {
                s: {k: (val * 9.9 if k in ("open", "high", "low", "close") else val * 99.0) for k, val in b.items()}
                for s, b in bars_b.items()
            }
        fb = eng_b.step_minute(fr["ts_sec"], bars_b, daily_bars_by_sym=d1_poison)
        tr_b.on_frame(fb)
        if i <= cutoff_idx:
            snaps_b.append((fb.wave_phase, fb.mkt_water_vr, {k: (v.price, v.vwap, v.horse_race_score, v.rank_vb_pct, v.kinetic_state) for k, v in fb.symbol_states.items()}, tr_b.equity))

    assert snaps_a == snaps_b


def test_columnar_zstd_storage_gap_backfill_and_prune(tmp_path: Path):
    store = CryptoDataStore(tmp_path)
    base_ts = int(datetime.datetime(2026, 12, 25, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    rows = []
    for m in range(120):
        # 故意留出 [30..49] 20 分钟缺口
        if 30 <= m < 50:
            continue
        p = 50000.0 + m * 2.0
        rows.append((base_ts + m * 60, p, p + 5, p - 5, p + 1, 10.0, (p + 1) * 10.0))
    arr = normalize_bars(rows, now_sec=base_ts + 86400)
    raw_bytes = encode_bars_columnar({"BTCUSDT": arr})
    decoded = decode_bars_columnar(raw_bytes)
    assert len(decoded["BTCUSDT"]) == len(arr)
    np.testing.assert_array_equal(decoded["BTCUSDT"]["ts_sec"], arr["ts_sec"])
    np.testing.assert_allclose(decoded["BTCUSDT"]["close"], arr["close"], rtol=1e-6)

    store.upsert_1m_bars("BTCUSDT", arr)
    flush_res = store.flush_compressed(force=True)
    assert flush_res["files_written"] == 1
    json_size = len(json.dumps(rows).encode("utf-8"))
    assert flush_res["compressed_bytes"] < json_size * 0.6  # Zstd 列式体积显著小于 JSON

    # 缺口检测（覆盖 [30..49] 20 分钟缺口；合并策略允许与更早全空窗口合并）
    gaps = store.detect_gaps_1m(["BTCUSDT"], now_sec=base_ts + 121 * 60, lookback_days=1)
    assert "BTCUSDT" in gaps
    assert any(g[0] <= base_ts + 30 * 60 and g[1] >= base_ts + 49 * 60 for g in gaps["BTCUSDT"])

    # Mock feed 自动对齐回补
    class _MockFeed:
        def fetch_klines(self, sym, interval="1m", start_sec=None, end_sec=None, limit=1000, freshness_tag="BACKFILL"):
            if interval == "1d":
                d_rows = [(base_ts - i * 86400, 49000, 50000, 48000, 49500, 1000, 49500000) for i in range(40, 0, -1)]
                return {"bars": normalize_bars(d_rows, now_sec=base_ts + 86400), "error": ""}
            fill = []
            for ts in range(int(start_sec), int(end_sec) + 1, 60):
                fill.append((ts, 50000, 50010, 49990, 50005, 12.0, 600060.0))
            return {"bars": normalize_bars(fill, now_sec=base_ts + 86400), "error": ""}

    bf_res = store.backfill_gaps(_MockFeed(), ["BTCUSDT"], now_sec=base_ts + 121 * 60, lookback_days=1, lookback_1d_days=30)
    assert bf_res["filled_1m_bars"] >= 20
    # 回补后缺口应归零
    gaps_after = store.detect_gaps_1m(["BTCUSDT"], now_sec=base_ts + 121 * 60, lookback_days=1)
    assert gaps_after == {}

    # 过期分片清理
    old_ts = int(datetime.datetime(2026, 10, 1, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    store.upsert_1m_bars("BTCUSDT", normalize_bars([(old_ts, 40000, 40010, 39990, 40000, 5.0, 200000.0)], now_sec=base_ts + 86400))
    store.flush_compressed(force=True)
    removed = store.prune_old_shards(retention_days=30, now_sec=base_ts + 86400)
    assert removed >= 1


def test_paper_trader_tp1_shield_hardstop_and_persistence(tmp_path: Path):
    cfg = CryptoEngineConfig(symbols=TEST_SYMS, initial_capital=10000.0, fee_rate=0.001, slippage_rate=0.0, hard_stop_pct=-3.5, tp1_pct=4.5)
    trader = CryptoPaperTrader(cfg)
    eng = CryptoTideV3Engine(TEST_SYMS)
    d1 = _make_synthetic_1d(TEST_SYMS, days=30, end_day="2026-12-26")
    base_ts = int(datetime.datetime(2026, 12, 26, 1, 0, tzinfo=datetime.timezone.utc).timestamp())

    # 手动开仓 100.0
    buy_ev = trader.manual_buy("BTCUSDT", 100.0, ts_sec=base_ts)
    assert buy_ev is not None
    orig_qty = trader.positions["BTCUSDT"].qty

    # 涨至 105.0 触发 TP1 减半并上移保本止损
    f1 = eng.step_minute(base_ts + 60, {"BTCUSDT": {"open": 100, "high": 105, "low": 100, "close": 105, "volume": 100, "quote_vol": 10500}}, daily_bars_by_sym=d1)
    evs1 = trader.on_frame(f1)
    assert any(e["rule_id"] == "S1_TP1_HALF" for e in evs1)
    assert trader.positions["BTCUSDT"].qty == pytest.approx(orig_qty * 0.5, rel=1e-4)
    assert trader.positions["BTCUSDT"].stop_price >= 100.2

    # 持久化与无损恢复
    store = CryptoDataStore(tmp_path)
    store.save_engine_state({"trader": trader.to_state_dict()})
    trader2 = CryptoPaperTrader(cfg)
    trader2.load_state_dict(store.load_engine_state()["trader"])
    assert "BTCUSDT" in trader2.positions
    assert trader2.positions["BTCUSDT"].qty == pytest.approx(trader.positions["BTCUSDT"].qty, rel=1e-6)

    # 跌破保本止损必须无条件硬止损清仓
    f2 = eng.step_minute(base_ts + 120, {"BTCUSDT": {"open": 105, "high": 105, "low": 99, "close": 99, "volume": 100, "quote_vol": 9900}}, daily_bars_by_sym=d1)
    evs2 = trader2.on_frame(f2)
    assert any(e["rule_id"] == "S3_HARD_STOP" for e in evs2)
    assert "BTCUSDT" not in trader2.positions


def test_fast_v3_replay_returns_all_variants(tmp_path: Path):
    store = CryptoDataStore(tmp_path)
    d1 = _make_synthetic_1d(TEST_SYMS, days=35, end_day="2026-12-26")
    for s, arr in d1.items():
        store.upsert_1d_bars(s, arr)
    frames = _make_synthetic_1m_day(TEST_SYMS, "2026-12-26", minutes=50)
    for s in TEST_SYMS:
        rows = [(f["ts_sec"], f["bars"][s]["open"], f["bars"][s]["high"], f["bars"][s]["low"], f["bars"][s]["close"], f["bars"][s]["volume"], f["bars"][s]["quote_vol"]) for f in frames]
        store.upsert_1m_bars(s, normalize_bars(rows, now_sec=frames[-1]["ts_sec"] + 300))

    rep = run_fast_v3_replay(store, TEST_SYMS, days=1)
    assert rep["frames_processed"] == 50
    assert len(rep["results"]) == 6
    assert all("profit_factor" in r and "win_rate_pct" in r for r in rep["results"])


def test_adaptive_route_falls_back_to_direct_on_proxy_error():
    calls = []

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class _FakeSession:
        trust_env = True

        def get(self, url, params=None, headers=None, proxies=None, timeout=None):
            calls.append(proxies)
            if proxies is not None:
                raise requests.exceptions.ProxyError("proxy offline")
            return _FakeResp()

    router = AdaptiveRouteSession(
        network_mode="auto",
        proxy_provider=lambda: {"enabled": True, "proxy_url": "http://127.0.0.1:7890"},
        session=_FakeSession(),  # type: ignore[arg-type]
    )
    data, route = router.get_json("https://example.com/api")
    assert data == {"ok": True}
    assert route == "direct"
    assert len(calls) == 2  # 先试代理失败，再自动切直连
    # 第二次请求因代理熔断直接走直连
    _, route2 = router.get_json("https://example.com/api")
    assert route2 == "direct"
    assert len(calls) == 3


def test_qt_main_dialog_double_click_follow_view_and_bg_service(tmp_path: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.ui.main_dialog import CryptoTideV3Dialog

    app = QApplication.instance() or QApplication([])
    cfg = CryptoEngineConfig(symbols=TEST_SYMS, poll_interval_sec=60, auto_trade_enabled=False)

    class _OfflineFeed(CryptoDataFeed):
        def fetch_tickers_24h(self, symbols):
            return {"tickers": {}, "source": "mock", "route": "direct", "freshness": "ERROR", "latency_ms": 1.0, "error": "offline", "fetch_ts": time.time()}

        def fetch_klines(self, symbol, interval="1m", **kwargs):
            return {"symbol": symbol, "interval": interval, "bars": np.empty(0, dtype=BAR_DTYPE), "source": "mock", "route": "direct", "freshness": "ERROR", "latency_ms": 1.0, "error": "offline", "fetch_ts": time.time()}

    svc = CryptoAutoEngineService(data_dir=tmp_path, config=cfg, feed=_OfflineFeed())
    d1 = _make_synthetic_1d(TEST_SYMS, days=35, end_day="2026-12-26")
    for s, arr in d1.items():
        svc.store.upsert_1d_bars(s, arr)
    frames = _make_synthetic_1m_day(TEST_SYMS, "2026-12-26", minutes=30)
    for s in TEST_SYMS:
        rows = [(f["ts_sec"], f["bars"][s]["open"], f["bars"][s]["high"], f["bars"][s]["low"], f["bars"][s]["close"], f["bars"][s]["volume"], f["bars"][s]["quote_vol"]) for f in frames]
        svc.store.upsert_1m_bars(s, normalize_bars(rows, now_sec=frames[-1]["ts_sec"] + 300))
    for f in frames:
        svc.engine.step_minute(f["ts_sec"], f["bars"], daily_bars_by_sym=d1)
    svc.store.flush_compressed(force=True)
    svc.start()

    dlg = CryptoTideV3Dialog(service=svc, auto_start_service=False)
    try:
        dlg._refresh_ui()
        assert dlg.tbl_radar.rowCount() == len(TEST_SYMS)

        # 双击打开潮汐钟摆 V3 跟单策略视图并验证多周期切换渲染 + 完整快捷键
        follow = dlg._open_follow_strategy_view("BTCUSDT")
        assert follow is not None
        for mode in ("1d", "3d", "5d", "10d", "20d", "15m", "1h", "4h", "day", "week", "month"):
            follow._set_period_mode(mode)
            pl = svc.get_chart_payload("BTCUSDT", mode)
            assert pl["period_mode"] == mode
            if mode in ("15m", "1h", "4h", "day", "week", "month"):
                assert pl["chart_mode"] == "kline"
        follow.repaint()
        app.processEvents()

        # 快捷键测试：1~9 直达、A/D 循环、↑↓ 翻币、X 放大、Esc 还原、T 置顶、0 复原
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QKeyEvent
        from PyQt6.QtCore import QEvent

        def _press(key):
            ev = QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier)
            follow._handle_shortcut_key(ev)

        _press(Qt.Key.Key_5)
        assert follow._period_mode == "20d"
        assert follow._period_btns["20d"].isChecked() is True
        assert "20日分时" in follow.lbl_active_period.text()
        assert "20日分时" in follow.windowTitle()
        assert "20日分时" in follow.chart._period_toast_text
        _press(Qt.Key.Key_7)
        assert follow._period_mode == "week"
        assert follow._period_btns["week"].isChecked() is True
        assert "周W" in follow.lbl_active_period.text()
        _press(Qt.Key.Key_8)
        assert follow._period_mode == "month"
        assert "月M" in follow.lbl_active_period.text()
        _press(Qt.Key.Key_9)
        assert follow._period_mode == "1h"
        _press(Qt.Key.Key_D)
        assert follow._period_mode == "4h"
        assert "4h" in follow.lbl_active_period.text()
        _press(Qt.Key.Key_A)
        assert follow._period_mode == "1h"
        follow.chart.repaint()

        _press(Qt.Key.Key_X)
        assert follow._chart_maximized is True
        _press(Qt.Key.Key_Escape)
        assert follow._chart_maximized is False

        _press(Qt.Key.Key_T)
        assert follow._stays_on_top is True
        _press(Qt.Key.Key_T)
        assert follow._stays_on_top is False

        prev_sym = follow._symbol
        _press(Qt.Key.Key_Down)
        assert follow._symbol != prev_sym
        _press(Qt.Key.Key_Up)
        assert follow._symbol == prev_sym

        _press(Qt.Key.Key_0)

        # 隐藏主窗后后台服务仍保持运行
        dlg.hide()
        app.processEvents()
        assert svc.is_running() is True
    finally:
        dlg.shutdown_service()
        app.processEvents()
        if dlg._follow_dlg is not None:
            dlg._follow_dlg.deleteLater()
        dlg.deleteLater()
        app.processEvents()
        assert svc.is_running() is False


def test_multiperiod_storage_case_isolation_and_resample(tmp_path: Path):
    """验证 '1m' 与 '1M'(月线) 在 Windows 大小写不敏感文件系统下互不覆盖，且重采样精确。"""
    from crypto_tide_v3.data_feed import normalize_interval
    from crypto_tide_v3.storage import interval_file_stem, resample_bars

    assert normalize_interval("1m") == "1m"
    assert normalize_interval("1M") == "1M"
    assert normalize_interval("M") == "1M"
    assert normalize_interval("W") == "1w"
    assert normalize_interval("D") == "1d"
    assert interval_file_stem("1M") == "1mo"
    assert interval_file_stem("1w") == "1wk"

    store = CryptoDataStore(tmp_path)
    d1 = _make_synthetic_1d(["BTCUSDT"], days=65, end_day="2026-12-26")["BTCUSDT"]
    w1 = resample_bars(d1, "1w")
    m1 = resample_bars(d1, "1M")
    assert len(w1) >= 9
    assert len(m1) >= 2
    assert float(w1[0]["high"]) >= max(float(w1[0]["open"]), float(w1[0]["close"]))

    store.upsert_interval_bars("1w", "BTCUSDT", w1)
    store.upsert_interval_bars("1M", "BTCUSDT", m1)
    store.flush_compressed(force=True)

    store2 = CryptoDataStore(tmp_path)
    store2.load_all()
    assert len(store2.get_interval_bars("1w", "BTCUSDT")) == len(w1)
    assert len(store2.get_interval_bars("1M", "BTCUSDT")) == len(m1)

    # 20d 分时混合 15m 载荷测试
    base_ts = int(datetime.datetime(2026, 12, 7, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    rows_15m = []
    for k in range(20 * 24 * 4):
        ts = base_ts + k * 900
        p = 50000.0 + k * 0.5
        rows_15m.append((ts, p, p + 10, p - 10, p + 2, 50.0, (p + 2) * 50.0))
    store2.upsert_interval_bars("15m", "BTCUSDT", normalize_bars(rows_15m, now_sec=base_ts + 86400 * 30))
    pl_20d = build_crypto_chart_payload("BTCUSDT", store2, period_mode="20d")
    assert pl_20d["period_mode"] == "20d"
    assert pl_20d["bar_resolution"] == "15m"
    assert pl_20d["actual_days"] >= 19
    assert len(pl_20d["v20_curve"]) == len(pl_20d["prices"])


def test_fragmented_gaps_are_merged_and_bounded(tmp_path: Path):
    """构造 120 处碎片小洞，验证 detect_gaps_1m 自动合并为少量区间，不再爆出上百段请求。"""
    store = CryptoDataStore(tmp_path)
    base_ts = int(datetime.datetime(2026, 12, 25, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    rows = []
    # 每隔 12 分钟挖一个 6 分钟小洞，总计超过 100 处
    for m in range(2000):
        if (m % 12) >= 6:
            continue
        p = 100.0 + m * 0.01
        rows.append((base_ts + m * 60, p, p + 0.5, p - 0.5, p, 10.0, 10.0 * p))
    store.upsert_1m_bars("TONUSDT", normalize_bars(rows, now_sec=base_ts + 86400 * 3))
    gaps = store.detect_gaps_1m(["TONUSDT"], now_sec=base_ts + 2005 * 60, lookback_days=2)
    assert "TONUSDT" in gaps
    assert len(gaps["TONUSDT"]) <= 3


def test_http_400_does_not_trip_proxy_breaker():
    """HTTP 400 业务错误不应误熔断健康的代理通道。"""
    class _FakeResp400:
        def raise_for_status(self):
            raise requests.exceptions.HTTPError("400 Bad Request")

        def json(self):
            return {}

    class _FakeSession400:
        trust_env = False

        def get(self, url, params=None, headers=None, proxies=None, timeout=None):
            return _FakeResp400()

    router = AdaptiveRouteSession(
        network_mode="auto",
        proxy_provider=lambda: {"enabled": True, "proxy_url": "http://127.0.0.1:7890"},
        session=_FakeSession400(),  # type: ignore[arg-type]
    )
    with pytest.raises(requests.exceptions.HTTPError):
        router.get_json("https://example.com/api")
    assert router.get_route_status()["proxy_breaker_remaining_sec"] == 0.0


def test_second_launch_warms_up_immediately_without_network(tmp_path: Path):
    """二次启动仅调用 load_persisted_state()（零网络）即产出完整雷达数据帧。"""
    d1 = _make_synthetic_1d(TEST_SYMS, days=35, end_day="2026-12-26")
    frames = _make_synthetic_1m_day(TEST_SYMS, "2026-12-26", minutes=40)
    st1 = CryptoDataStore(tmp_path)
    for s, arr in d1.items():
        st1.upsert_1d_bars(s, arr)
    for s in TEST_SYMS:
        rows = [(f["ts_sec"], f["bars"][s]["open"], f["bars"][s]["high"], f["bars"][s]["low"], f["bars"][s]["close"], f["bars"][s]["volume"], f["bars"][s]["quote_vol"]) for f in frames]
        st1.upsert_1m_bars(s, normalize_bars(rows, now_sec=frames[-1]["ts_sec"] + 300))
    st1.flush_compressed(force=True)

    svc2 = CryptoAutoEngineService(data_dir=tmp_path, config=CryptoEngineConfig(symbols=TEST_SYMS))
    svc2.load_persisted_state()
    snap = svc2.get_ui_snapshot()
    assert len(snap["radar_rows"]) == len(TEST_SYMS)
    assert snap["btc_price_text"] != "--"


def test_close_dialog_without_bg24x7_auto_persists_dirty_data(tmp_path: Path):
    """未勾选后台 24×7 直接关闭窗口时，脏 1m 数据与状态必须自动原子 Zstd 落盘。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.ui.main_dialog import CryptoTideV3Dialog

    app = QApplication.instance() or QApplication([])
    cfg = CryptoEngineConfig(symbols=TEST_SYMS, keep_running_in_background=False)
    svc = CryptoAutoEngineService(data_dir=tmp_path, config=cfg)
    base_ts = int(datetime.datetime(2026, 12, 27, 6, 0, tzinfo=datetime.timezone.utc).timestamp())
    svc.store.upsert_1m_bars(
        "BTCUSDT",
        normalize_bars([(base_ts, 49200.0, 49250.0, 49180.0, 49220.0, 15.0, 738300.0)], now_sec=base_ts + 60),
    )

    dlg = CryptoTideV3Dialog(service=svc, auto_start_service=False)
    try:
        dlg.chk_bg_24x7.setChecked(False)
        dlg.close()
        app.processEvents()
    finally:
        dlg.deleteLater()
        app.processEvents()

    verify_store = CryptoDataStore(tmp_path)
    verify_store.load_all()
    btc = verify_store.get_1m_bars("BTCUSDT")
    assert len(btc) == 1
    assert int(btc[0]["ts_sec"]) == base_ts


def test_pinned_symbols_default_toggle_and_sort(tmp_path: Path):
    """默认优先关注包含 BTC/ETH/SOL/BNB；按数值升降序排序时置顶币种稳居最前，且 UserRole 存纯净代码。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.ui.main_dialog import CryptoTideV3Dialog

    app = QApplication.instance() or QApplication([])
    cfg = CryptoEngineConfig(symbols=TEST_SYMS)
    assert "BTCUSDT" in cfg.pinned_symbols and "ETHUSDT" in cfg.pinned_symbols

    svc = CryptoAutoEngineService(data_dir=tmp_path, config=cfg)
    d1 = _make_synthetic_1d(TEST_SYMS, days=30, end_day="2026-12-26")
    frames = _make_synthetic_1m_day(TEST_SYMS, "2026-12-26", minutes=30)
    for fr in frames:
        svc.engine.step_minute(fr["ts_sec"], fr["bars"], daily_bars_by_sym=d1)

    dlg = CryptoTideV3Dialog(service=svc, auto_start_service=False)
    try:
        dlg._refresh_ui()
        # 无论按日涨跌升序还是降序，置顶的 BTCUSDT/ETHUSDT/SOLUSDT 始终排在前 3 行
        dlg._on_radar_header_clicked(3)
        dlg._on_radar_header_clicked(3)
        top3 = [dlg._row_symbol(dlg.tbl_radar, r, 0) for r in range(3)]
        assert top3 == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
        assert "📌 BTCUSDT" in dlg.tbl_radar.item(0, 0).text()

        # 置顶 DOGEUSDT 到首位
        svc.toggle_pinned_symbol("DOGEUSDT", move_top=True)
        dlg._refresh_ui()
        assert dlg._row_symbol(dlg.tbl_radar, 0, 0) == "DOGEUSDT"

        # 仅看优先关注过滤（BNBUSDT 不在 TEST_SYMS 内，故交集为 4 只）
        dlg.chk_only_pinned.setChecked(True)
        expected_cnt = len(set(svc.cfg.pinned_symbols) & set(TEST_SYMS))
        assert dlg.tbl_radar.rowCount() == expected_cnt
        dlg.chk_only_pinned.setChecked(False)
        assert dlg.tbl_radar.rowCount() == len(TEST_SYMS)
    finally:
        dlg.deleteLater()
        app.processEvents()


def test_yahoo_override_and_outlier_cache_self_heal(tmp_path: Path):
    """TONUSDT 映射至 TON11419-USD，且缓存价格偏离实时 >5x 时自动清除污染缓存。"""
    from crypto_tide_v3.data_feed import _symbol_to_yahoo

    assert _symbol_to_yahoo("TONUSDT") == "TON11419-USD"
    assert _symbol_to_yahoo("BTCUSDT") == "BTC-USD"

    cfg = CryptoEngineConfig(symbols=["BTCUSDT", "TONUSDT"])

    class _FakeLiveFeed(CryptoDataFeed):
        def fetch_tickers_24h(self, symbols):
            return {
                "tickers": {
                    "BTCUSDT": {"price": 50000.0, "pct_24h": 0.5, "high_24h": 50500.0, "low_24h": 49500.0, "volume_24h": 1000.0, "quote_vol_24h": 5e7},
                    "TONUSDT": {"price": 1.60, "pct_24h": -0.2, "high_24h": 1.65, "low_24h": 1.55, "volume_24h": 10000.0, "quote_vol_24h": 16000.0},
                },
                "source": "binance", "route": "direct", "freshness": "LIVE", "latency_ms": 10.0, "error": "", "fetch_ts": time.time(),
            }

        def fetch_klines(self, symbol, interval="1m", **kwargs):
            return {"symbol": symbol, "interval": interval, "bars": np.empty(0, dtype=BAR_DTYPE), "source": "binance", "route": "direct", "freshness": "LIVE", "latency_ms": 10.0, "error": "", "fetch_ts": time.time()}

    svc = CryptoAutoEngineService(data_dir=tmp_path, config=cfg, feed=_FakeLiveFeed())
    base_ts = int(datetime.datetime(2026, 12, 26, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    # 注入 Yahoo 错映的 TON $0.00138 污染日线
    svc.store.upsert_1d_bars("TONUSDT", normalize_bars([(base_ts, 0.00138, 0.0014, 0.0013, 0.00138, 100.0, 0.138)], now_sec=base_ts + 86400 * 2))
    svc._poll_live_once()
    assert len(svc.store.get_1d_bars("TONUSDT")) == 0
    assert svc._backfill_requested.is_set() is True


def test_ctv4_extreme_compression_precision_and_tier_compaction(tmp_path: Path):
    """验证 CTV4 编解码精度、向后兼容 CTV3、极限压缩比及 1m->15m 冷热分层归档。"""
    from crypto_tide_v3.storage import encode_bars_ctv3, decode_bars_ctv4

    base_ts = int(datetime.datetime(2026, 12, 20, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    rng = np.random.default_rng(123)
    btc_rows = []
    pepe_rows = []
    px_b, px_p = 50000.0, 0.00001234
    for m in range(300):
        ts = base_ts + m * 60
        px_b *= 1.0 + float(rng.uniform(-0.0005, 0.0005))
        px_p *= 1.0 + float(rng.uniform(-0.002, 0.002))
        vb = float(rng.uniform(5.0, 25.0))
        vp = float(rng.uniform(1e6, 5e6))
        btc_rows.append((ts, px_b, px_b * 1.0004, px_b * 0.9996, px_b * 1.0001, vb, px_b * vb))
        pepe_rows.append((ts, px_p, px_p * 1.001, px_p * 0.999, px_p * 1.0002, vp, px_p * vp))
    dmap = {
        "BTCUSDT": normalize_bars(btc_rows, now_sec=base_ts + 86400 * 10),
        "PEPEUSDT": normalize_bars(pepe_rows, now_sec=base_ts + 86400 * 10),
    }

    # CTV4 编解码精度 & 时间戳无损
    raw_v4 = encode_bars_columnar(dmap)
    assert raw_v4[:4] == b"CTV4"
    dec_v4 = decode_bars_ctv4(raw_v4)
    for sym in ("BTCUSDT", "PEPEUSDT"):
        np.testing.assert_array_equal(dec_v4[sym]["ts_sec"], dmap[sym]["ts_sec"])
        np.testing.assert_allclose(dec_v4[sym]["close"], dmap[sym]["close"], rtol=5e-4)

    # 向下兼容旧 CTV3
    raw_v3 = encode_bars_ctv3(dmap)
    dec_v3 = decode_bars_columnar(raw_v3)
    np.testing.assert_array_equal(dec_v3["BTCUSDT"]["ts_sec"], dmap["BTCUSDT"]["ts_sec"])

    # 极限压缩比验证
    store = CryptoDataStore(tmp_path)
    for sym, arr in dmap.items():
        store.upsert_1m_bars(sym, arr)
    res = store.flush_compressed(force=True, level=12)
    assert res["compression_ratio"] >= 4.0

    # 冷热分层归档 1m -> 15m
    tier = store.tier_compact_1m_to_15m(hot_1m_days=2, now_sec=base_ts + 86400 * 5)
    assert tier["archived_days"] == 1
    assert len(store.get_interval_bars("15m", "BTCUSDT")) >= 15
    assert len(list(store.dir_1m.iterdir())) == 0


def test_magnetic_dock_contract_and_dock_now(tmp_path: Path):
    """验证 CryptoTideV3Dialog 完整磁吸契约、moveEvent 触发 snap_timer 及一键磁吸按钮。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.ui.main_dialog import CryptoTideV3Dialog

    app = QApplication.instance() or QApplication([])
    cfg = CryptoEngineConfig(symbols=TEST_SYMS, poll_interval_sec=60, auto_trade_enabled=False)
    svc = CryptoAutoEngineService(data_dir=tmp_path, config=cfg)
    dlg = CryptoTideV3Dialog(service=svc, auto_start_service=False, layout_path=tmp_path / "dock_test_layout.json")
    try:
        assert hasattr(dlg, "anchor_edge")
        assert hasattr(dlg, "is_hidden_state")
        assert hasattr(dlg, "snap_timer")
        assert hasattr(dlg, "hover_timer")
        assert hasattr(dlg, "btn_dock_now")

        calls = []

        class _MockDock:
            def detect_and_snap(self, force_nearest=False):
                calls.append(("snap", force_nearest))
                dlg.anchor_edge = "right"
                return "right"

            def hide_to_edge(self):
                calls.append(("hide",))
                dlg.is_hidden_state = True
                return True

            def show_normal_position(self, **kwargs):
                calls.append(("show",))
                dlg.is_hidden_state = False
                return True

            def on_window_closed(self):
                calls.append(("close",))

            def handle_key_press(self, event):
                return False

        dlg._magnetic_dock = _MockDock()
        dlg.show()
        dlg.move(10, 10)
        app.processEvents()
        assert dlg.snap_timer.isActive() is True

        dlg.dock_now()
        assert ("snap", True) in calls
        assert ("hide",) in calls
        assert dlg.is_hidden_state is True

        dlg.dock_now()
        assert ("show",) in calls
        assert dlg.is_hidden_state is False
    finally:
        dlg.shutdown_service()
        dlg.deleteLater()
        app.processEvents()


def test_auto_open_restore_lifecycle(tmp_path: Path):
    """验证对齐 ATS 的启动自动打开/关闭恢复生命周期（is_open + 磁吸状态持久化）。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.ui.main_dialog import CryptoTideV3Dialog, should_auto_open_crypto_tide_v3

    app = QApplication.instance() or QApplication([])
    layout_file = tmp_path / "crypto_tide_v3_ui_layout.json"
    assert should_auto_open_crypto_tide_v3(layout_file) is False

    cfg = CryptoEngineConfig(symbols=TEST_SYMS, keep_running_in_background=False)
    svc = CryptoAutoEngineService(data_dir=tmp_path, config=cfg)

    # 1. 打开后随 ATS 关闭 -> 保留 is_open=True 与磁吸状态
    dlg1 = CryptoTideV3Dialog(service=svc, auto_start_service=False, layout_path=layout_file)
    try:
        dlg1.show()
        dlg1.anchor_edge = "right"
        dlg1.is_hidden_state = True
        dlg1._closing_with_ats = True
        dlg1.shutdown_service(preserve_open_state=True)
        app.processEvents()
    finally:
        dlg1.deleteLater()
        app.processEvents()

    assert should_auto_open_crypto_tide_v3(layout_file) is True
    saved = json.loads(layout_file.read_text(encoding="utf-8"))
    assert saved["anchor_edge"] == "right"
    assert saved["is_hidden_state"] is True

    # 2. 用户主动点「彻底退出」 -> is_open=False
    dlg2 = CryptoTideV3Dialog(service=svc, auto_start_service=False, layout_path=layout_file)
    try:
        dlg2.show()
        dlg2._on_force_exit_clicked()
        app.processEvents()
    finally:
        dlg2.deleteLater()
        app.processEvents()
    assert should_auto_open_crypto_tide_v3(layout_file) is False

    # 3. 未勾选后台 24x7 主动点 × 关闭 -> is_open=False
    dlg3 = CryptoTideV3Dialog(service=svc, auto_start_service=False, layout_path=layout_file)
    try:
        dlg3.show()
        dlg3.chk_bg_24x7.setChecked(False)
        dlg3.close()
        app.processEvents()
    finally:
        dlg3.deleteLater()
        app.processEvents()
    assert should_auto_open_crypto_tide_v3(layout_file) is False


def test_usdt_quote_vol_water_fairness_with_pepe():
    """加入 PEPEUSDT 超低价海量代币后，BTCUSDT 按 USDT 成交额计水的占比仍应占绝对主导。"""
    syms = ["BTCUSDT", "PEPEUSDT"]
    d1 = _make_synthetic_1d(syms, days=15, end_day="2026-12-26")
    # 覆写为 BTC 高成交额低枚数、PEPE 极高枚数极低成交额
    for i in range(len(d1["BTCUSDT"])):
        d1["BTCUSDT"][i]["volume"] = 1000.0
        d1["BTCUSDT"][i]["quote_vol"] = 50_000_000.0
    for i in range(len(d1["PEPEUSDT"])):
        d1["PEPEUSDT"][i]["volume"] = 1e12
        d1["PEPEUSDT"][i]["quote_vol"] = 1_000_000.0

    eng = CryptoTideV3Engine(syms)
    base_ts = int(datetime.datetime(2026, 12, 26, 2, 0, tzinfo=datetime.timezone.utc).timestamp())
    fr = None
    for m in range(10):
        fr = eng.step_minute(
            base_ts + m * 60,
            {
                "BTCUSDT": {"open": 50000.0, "high": 50050.0, "low": 49950.0, "close": 50020.0, "volume": 10.0, "quote_vol": 500_000.0},
                "PEPEUSDT": {"open": 0.00001, "high": 0.0000101, "low": 0.0000099, "close": 0.00001, "volume": 1e9, "quote_vol": 10_000.0},
            },
            daily_bars_by_sym=d1,
        )
    assert fr is not None
    btc_st = fr.symbol_states["BTCUSDT"]
    assert btc_st.water_share_bps > 9000.0
    assert btc_st.water_conc > 0.5


def test_repeated_warmup_preserves_nonzero_water_and_obv(tmp_path: Path):
    """连续两次调用 _warmup_engine_from_store() 后，水量/OBV/吸水集中度均不得归零。"""
    d1 = _make_synthetic_1d(TEST_SYMS, days=35, end_day="2026-12-26")
    today_str = ts_to_utc_day(int(time.time()))
    yday_dt = datetime.datetime.strptime(today_str, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc) - datetime.timedelta(days=1)
    yday_str = yday_dt.strftime("%Y-%m-%d")

    store = CryptoDataStore(tmp_path)
    for s, arr in d1.items():
        store.upsert_1d_bars(s, arr)
    for day_s in (yday_str, today_str):
        frames = _make_synthetic_1m_day(TEST_SYMS, day_s, minutes=40)
        for s in TEST_SYMS:
            rows = [(f["ts_sec"], f["bars"][s]["open"], f["bars"][s]["high"], f["bars"][s]["low"], f["bars"][s]["close"], f["bars"][s]["volume"], f["bars"][s]["quote_vol"]) for f in frames]
            store.upsert_1m_bars(s, normalize_bars(rows, now_sec=time.time() + 86400))
    store.flush_compressed(force=True)

    svc = CryptoAutoEngineService(data_dir=tmp_path, config=CryptoEngineConfig(symbols=TEST_SYMS))
    svc.load_persisted_state()
    svc._warmup_engine_from_store()
    fr = svc.engine.last_frame
    assert fr is not None
    assert fr.mkt_water_vr > 0.0
    btc = fr.symbol_states["BTCUSDT"]
    assert btc.water_conc > 0.0
    assert btc.obv != 0.0


def test_chart_payload_emits_historical_escape_signals(tmp_path: Path):
    """回归 ATS 原版 detect_pendulum_escape_bar(): 窄幅压缩+黄金坑拉回放量精准打标，且不刷屏。"""
    store = CryptoDataStore(tmp_path)
    base_ts = int(datetime.datetime(2026, 12, 22, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    # 构造 MA 极窄压缩日线（MA带宽 <= 2.5%, bias20 接近 0, td_sell=0）
    d1_rows = []
    for d in range(30, 0, -1):
        ts = base_ts - d * 86400
        p = 50000.0 + (20.0 if d % 2 == 0 else -20.0)
        d1_rows.append((ts, p, p + 120.0, p - 120.0, p, 1000.0, p * 1000.0))
    store.upsert_1d_bars("BTCUSDT", normalize_bars(d1_rows, now_sec=base_ts + 86400 * 10))

    # Day 0: 向下砸坑 -3.0% 后放量拉回全收复站稳 VW/3V/5V/20V；Day 1~3: 窄幅震荡不应刷屏
    rows_15m = []
    for i in range(4 * 96):
        day_i = i // 96
        bar_i = i % 96
        if day_i == 0:
            if bar_i < 20:
                px, lo, hi, v = 49800.0, 49750.0, 49850.0, 20.0
            elif bar_i < 30:
                # 黄金坑砸至 48500 (-3%)
                px, lo, hi, v = 48600.0, 48500.0, 49000.0, 25.0
            elif bar_i < 42:
                # 放量拉回全收复至 50300，保持 close_pos >= 0.85, vw_bias <= 1.8%
                px, lo, hi, v = 50250.0, 50000.0, 50300.0, 120.0
            else:
                px, lo, hi, v = 50320.0, 50250.0, 50380.0, 40.0
        else:
            px = 50300.0 + (15.0 if bar_i % 2 == 0 else -15.0)
            lo, hi, v = px - 30.0, px + 30.0, 10.0
        rows_15m.append((base_ts + i * 900, px, hi, lo, px, v, px * v))
    store.upsert_interval_bars("15m", "BTCUSDT", normalize_bars(rows_15m, now_sec=base_ts + 86400 * 10))

    pl = build_crypto_chart_payload("BTCUSDT", store, period_mode="5d")
    assert "escape_summary" in pl
    assert "trend_arrows" in pl
    assert len(pl["chart_signals"]) >= 1
    assert len(pl["chart_signals"]) <= 4
    buy_sigs = [s for s in pl["chart_signals"] if "BUY" in str(s.get("kind", ""))]
    assert len(buy_sigs) >= 1


def test_strict_ats_v3_gates_block_weak_escape_and_enforce_daily_cap():
    """验证严格 ATS V3 门控拦截弱股逃逸/无底座 K1，并强制执行 daily_trade_cap。"""
    from crypto_tide_v3.v3_engine import CryptoSymbolSignalState, CryptoV3FrameResult

    cfg = CryptoEngineConfig(symbols=TEST_SYMS, daily_trade_cap=1, max_positions=6, auto_trade_enabled=True)
    trader = CryptoPaperTrader(cfg)
    base_ts = int(datetime.datetime(2026, 12, 26, 3, 0, tzinfo=datetime.timezone.utc).timestamp())

    def _mk_state(sym: str, score: float, triggered: List[str]) -> CryptoSymbolSignalState:
        return CryptoSymbolSignalState(
            symbol=sym, name=sym, sectors=["主流权重"], price=100.0,
            vwap=99.0, v3=98.0, v5=97.0, obv=100.0, maobv=80.0, obv_strong=True,
            horse_race_score=score, rank_vb_pct=92.0, water_conc=2.0,
            triggered_variants=triggered, fresh=True,
        )

    frame = CryptoV3FrameResult(
        ts_sec=base_ts, utc_day="2026-12-26", hhmm_str="03:00", slot_idx=180,
        wave_phase="CHOP_ROTATION", wave_label="震荡轮动",
        mkt_up_ratio=50.0, mkt_avg_dp=0.1, mkt_med_dp=0.0, mkt_water_vr=1.0, mkt_water_accel=0.0,
        mkt_cum_quote_vol=1e7, sector_summaries=[], ecology_events=[],
        symbol_states={
            "BTCUSDT": _mk_state("BTCUSDT", 80.0, ["V7_RACE_KINETIC"]),
            "ETHUSDT": _mk_state("ETHUSDT", 78.0, ["V7_RACE_KINETIC"]),
        },
    )
    evs = trader.on_frame(frame)
    buys = [e for e in evs if e["side"] == "BUY"]
    assert len(buys) == 1
    assert buys[0]["symbol"] == "BTCUSDT"

    # 再推进一帧，虽然 ETHUSDT 满足条件，但当日已达 daily_trade_cap=1 不得再开仓
    frame2 = CryptoV3FrameResult(
        ts_sec=base_ts + 60, utc_day="2026-12-26", hhmm_str="03:01", slot_idx=181,
        wave_phase="CHOP_ROTATION", wave_label="震荡轮动",
        mkt_up_ratio=50.0, mkt_avg_dp=0.1, mkt_med_dp=0.0, mkt_water_vr=1.0, mkt_water_accel=0.0,
        mkt_cum_quote_vol=1e7, sector_summaries=[], ecology_events=[],
        symbol_states={"ETHUSDT": _mk_state("ETHUSDT", 85.0, ["V7_RACE_KINETIC"])},
    )
    assert trader.on_frame(frame2) == []

    # 弱股（低赛马分 / 低 RankVB）在引擎真实 step_minute 中不应触发 ESCAPE_E1_E2_E3
    d1 = _make_synthetic_1d(TEST_SYMS, days=35, end_day="2026-12-26")
    eng = CryptoTideV3Engine(TEST_SYMS)
    fr_eng = eng.step_minute(
        base_ts,
        {s: {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0, "quote_vol": 100.0} for s in TEST_SYMS},
        daily_bars_by_sym=d1,
    )
    for st in fr_eng.symbol_states.values():
        assert "ESCAPE_E1_E2_E3" not in st.triggered_variants or (st.rank_vb_pct >= 75.0 and st.horse_race_score >= 55.0)


def test_local_timezone_formatting_for_trades_and_charts(tmp_path: Path):
    """验证成交时间按系统本地时区展示且保留 time_utc，图表载荷含 local_dates/local_hhmms/tz_label。"""
    from crypto_tide_v3.paper_trader import _fmt_ts

    ts = int(datetime.datetime(2026, 12, 27, 6, 30, tzinfo=datetime.timezone.utc).timestamp())
    expected_local = datetime.datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M")
    assert _fmt_ts(ts) == expected_local

    trader = CryptoPaperTrader(CryptoEngineConfig(symbols=TEST_SYMS))
    ev = trader.manual_buy("BTCUSDT", 50000.0, ts_sec=ts)
    assert ev is not None
    assert ev["time_str"] == expected_local
    assert ev["time_utc"] == "2026-12-27 06:30"

    store = CryptoDataStore(tmp_path)
    frames = _make_synthetic_1m_day(["BTCUSDT"], "2026-12-27", minutes=20)
    rows = [(f["ts_sec"], f["bars"]["BTCUSDT"]["open"], f["bars"]["BTCUSDT"]["high"], f["bars"]["BTCUSDT"]["low"], f["bars"]["BTCUSDT"]["close"], f["bars"]["BTCUSDT"]["volume"], f["bars"]["BTCUSDT"]["quote_vol"]) for f in frames]
    store.upsert_1m_bars("BTCUSDT", normalize_bars(rows, now_sec=ts + 86400))
    pl = build_crypto_chart_payload("BTCUSDT", store, period_mode="1d")
    assert "local_dates" in pl and "local_hhmms" in pl and "tz_label" in pl
    assert len(pl["local_dates"]) == len(pl["prices"])


def test_audit_evolution_features_mfe_mae_and_near_miss():
    """验证成交携带特征/MFE/MAE/护盾计数，NEAR_MISS 节流采集，且 analyze_audit_evolution 正常归因。"""
    from crypto_tide_v3.paper_trader import analyze_audit_evolution
    from crypto_tide_v3.v3_engine import CryptoSymbolSignalState, CryptoV3FrameResult

    cfg = CryptoEngineConfig(symbols=["BTCUSDT", "ETHUSDT"], daily_trade_cap=4, enable_near_miss_audit=True, hard_stop_pct=-3.5, tp1_pct=4.5)
    trader = CryptoPaperTrader(cfg)
    base_ts = int(datetime.datetime(2026, 12, 26, 4, 0, tzinfo=datetime.timezone.utc).timestamp())

    def _fr(ts: int, btc_px: float, eth_score: float = 70.0) -> CryptoV3FrameResult:
        return CryptoV3FrameResult(
            ts_sec=ts, utc_day="2026-12-26", hhmm_str="04:00", slot_idx=240,
            wave_phase="CHOP_ROTATION", wave_label="震荡轮动",
            mkt_up_ratio=55.0, mkt_avg_dp=0.5, mkt_med_dp=0.2, mkt_water_vr=1.2, mkt_water_accel=0.05,
            mkt_cum_quote_vol=1e8, sector_summaries=[], ecology_events=[],
            symbol_states={
                "BTCUSDT": CryptoSymbolSignalState(
                    symbol="BTCUSDT", name="比特币", sectors=["主流权重"], price=btc_px,
                    vwap=99.0, v3=98.0, v5=97.0, obv=100.0, maobv=80.0, obv_strong=True,
                    horse_race_score=82.0, rank_vb_pct=93.0, water_conc=2.2, compact_fs=62.0,
                    triggered_variants=["V7_RACE_KINETIC"] if btc_px == 100.0 else [], fresh=True,
                ),
                "ETHUSDT": CryptoSymbolSignalState(
                    symbol="ETHUSDT", name="以太坊", sectors=["主流权重"], price=2500.0,
                    vwap=2490.0, v3=2480.0, v5=2470.0, obv=50.0, maobv=60.0, obv_strong=False,
                    horse_race_score=eth_score, rank_vb_pct=80.0, water_conc=1.1,
                    audit_gates=[{"gate": "OBV 站上 MAOBV(30)", "ok": False, "value": "50 vs 60"}],
                    triggered_variants=[], fresh=True,
                ),
            },
        )

    audit_log: List[Dict[str, Any]] = []
    nm1: List[Dict[str, Any]] = []
    audit_log.extend(trader.on_frame(_fr(base_ts, 100.0), near_miss_out=nm1))
    audit_log.extend(nm1)
    assert len(nm1) == 1
    assert nm1[0]["event_type"] == "NEAR_MISS"
    assert nm1[0]["symbol"] == "ETHUSDT"

    # 10 分钟内同币不得重复记录 NEAR_MISS
    nm2: List[Dict[str, Any]] = []
    audit_log.extend(trader.on_frame(_fr(base_ts + 600, 102.0), near_miss_out=nm2))
    assert len(nm2) == 0

    # 回落触及硬止损平仓，验证 MFE >= 1.5% 与 entry/exit_features 完整落盘
    evs_exit = trader.on_frame(_fr(base_ts + 1200, 95.0))
    audit_log.extend(evs_exit)
    sell_rec = [e for e in evs_exit if e["side"] == "SELL"][0]
    assert sell_rec["position_id"].startswith("BTCUSDT_")
    assert sell_rec["strategy_version"] == cfg.strategy_version
    assert sell_rec["mfe_pct"] >= 1.5
    assert sell_rec["mae_pct"] <= -4.0
    assert isinstance(sell_rec["entry_features"], dict) and "horse_race_score" in sell_rec["entry_features"]
    assert isinstance(sell_rec["exit_features"], dict) and "price" in sell_rec["exit_features"]

    evo = analyze_audit_evolution(audit_log)
    assert evo["total_closed_waves"] == 1
    assert evo["near_miss_count"] == 1
    assert evo["top_near_miss_gates"][0]["gate"] == "OBV 站上 MAOBV(30)"
    assert len(evo["suggestions"]) >= 1


def test_single_read_timeout_does_not_trip_proxy_breaker_until_streak():
    """单次 ReadTimeout 仅临时降级直连不熔断全局代理，连续第 2 次才触发 120s 熔断。"""
    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class _FakeSession:
        trust_env = False

        def get(self, url, params=None, headers=None, proxies=None, timeout=None):
            if proxies is not None:
                raise requests.exceptions.ReadTimeout("slow upstream")
            return _FakeResp()

    router = AdaptiveRouteSession(
        network_mode="auto",
        proxy_provider=lambda: {"enabled": True, "proxy_url": "http://127.0.0.1:7890"},
        session=_FakeSession(),  # type: ignore[arg-type]
    )
    _, r1 = router.get_json("https://example.com/1")
    assert r1 == "direct"
    assert router.get_route_status()["proxy_breaker_remaining_sec"] == 0.0

    _, r2 = router.get_json("https://example.com/2")
    assert r2 == "direct"
    assert router.get_route_status()["proxy_breaker_remaining_sec"] > 0.0


def test_binance_451_auto_skips_to_vision_and_htx_ticker_fallback():
    """api.binance.com 451 自动冷却并切 data-api.binance.vision；Binance+Gate 失败时回退 HTX tickers。"""
    now_ms = int((time.time() - 60) * 1000)

    class _Resp:
        def __init__(self, code: int, payload: Any):
            self.status_code = code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                err = requests.exceptions.HTTPError(f"HTTP {self.status_code}")
                err.response = self
                raise err

        def json(self):
            return self._payload

    class _ClusterSess:
        trust_env = False

        def get(self, url, params=None, headers=None, proxies=None, timeout=None):
            if "api.binance.com" in url:
                return _Resp(451, {})
            if "data-api.binance.vision" in url and "klines" in url:
                return _Resp(200, [[now_ms, "50000", "50100", "49900", "50050", "10", now_ms + 59999, "500500"]])
            raise requests.exceptions.ConnectionError("unreachable")

    feed_a = CryptoDataFeed(
        network_mode="direct",
        proxy_provider=lambda: {"enabled": False, "proxy_url": ""},
        session=_ClusterSess(),  # type: ignore[arg-type]
    )
    # 主动标记 api.binance.com 451，验证进入 cooled_hosts
    err451 = requests.exceptions.HTTPError("451")
    err451.response = _Resp(451, {})
    feed_a.router.mark_host_error("https://api.binance.com", err451)
    assert "api.binance.com" in feed_a.router.get_route_status()["cooled_hosts"]

    k_res = feed_a.fetch_klines("BTCUSDT", "1m", limit=1)
    assert k_res["source"] == "binance_data"
    assert len(k_res["bars"]) == 1

    class _HtxFallbackSess:
        trust_env = False

        def get(self, url, params=None, headers=None, proxies=None, timeout=None):
            if "huobi.pro/market/tickers" in url:
                return _Resp(200, {"data": [{"symbol": "btcusdt", "open": 49000.0, "close": 50000.0, "high": 50500.0, "low": 48800.0, "amount": 100.0, "vol": 5000000.0}]})
            raise requests.exceptions.ConnectionError("down")

    feed_b = CryptoDataFeed(
        network_mode="direct",
        proxy_provider=lambda: {"enabled": False, "proxy_url": ""},
        session=_HtxFallbackSess(),  # type: ignore[arg-type]
    )
    t_res = feed_b.fetch_tickers_24h(["BTCUSDT"])
    assert t_res["source"] == "htx"
    assert t_res["tickers"]["BTCUSDT"]["price"] == pytest.approx(50000.0)
    assert t_res["tickers"]["BTCUSDT"]["pct_24h"] == pytest.approx((50000.0 / 49000.0 - 1.0) * 100.0, rel=1e-4)
