# -*- coding: utf-8 -*-
import gzip
import json
import os
import pickle
import tracemalloc

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pandas as pd
from PyQt6.QtWidgets import QApplication

from ats.fusion.market_tide import MINUTES, TideDay, TideSource
from ats.fusion.replay import day_bounds
from ats.fusion.tide_v3_shadow import TideV3LiveWorker
from ats.ui.market_tide_dialog import MarketTideDialog
from realtime_data_service import KLINE_DTYPE, MinuteKlineCache

_QAPP = None


def _get_qapp():
    global _QAPP
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QAPP = app
    return app


def _write_bidding_snapshot(root, day_stamp, codes):
    snap_dir = root / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "data_date": f"{day_stamp[:4]}-{day_stamp[4:6]}-{day_stamp[6:]}",
        "meta_cols": {
            "code": codes,
            "n": [f"股{c}" for c in codes],
            "c": ["通信设备;光模块" for _ in codes],
            "lc": [10.0 for _ in codes],
            "lh": [10.4 for _ in codes],
            "ll": [9.8 for _ in codes],
        },
    }
    p = snap_dir / f"bidding_{day_stamp}.json.gz"
    p.write_bytes(gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8")))
    return p


def _save_cache_pkl(path, cache_dict):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        pickle.dump({"__version__": 2, "data": cache_dict}, f)
    os.replace(tmp, path)


def test_missing_previous_close_is_not_open_price_and_live_quote_fills_current():
    day = '2026-11-27'
    codes = [f'300{i:03d}' for i in range(10)]
    td = TideDay(day, {code: (code, '测试板块') for code in codes}, '2026-11-26')
    ids = np.arange(len(codes))
    for slot, price in ((10, 11.0), (15, 11.1)):
        td.insert(ids, np.full(len(ids), int(MINUTES[slot]) * 60 + 59), np.full(len(ids), price))
    td.calculate()
    assert np.isnan(td.day_pct_stock[15]).all()
    assert np.isnan(td.day_pct[15]).all()
    start, _ = day_bounds(day)
    frame = pd.DataFrame({'ticktime': [f'{day} 09:50:10'] * len(codes),
                          'trade': [11.2] * len(codes), 'last_close': [10.0] * len(codes)}, index=codes)
    assert td.import_frame(frame, start + 20 * 60 + 9 * 3600 + 31 * 60) == len(codes)
    td.calculate()
    assert np.isnan(td.day_pct_stock[15]).all()
    assert np.allclose(td.day_pct_stock[20], 12.0, atol=0.01)
    corrected = frame.copy()
    corrected['ticktime'] = f'{day} 09:51:10'
    corrected['last_close'] = 10.5
    assert td.import_frame(corrected, start + 10 * 3600) == len(codes)
    td.calculate()
    assert np.allclose(td.prev_close, 10.0)


def test_industry_map_is_refreshed_at_day_boundary(monkeypatch):
    import ats.fusion.market_tide as module
    reads = []
    monkeypatch.setattr(module, 'read_industry_map', lambda: reads.append(len(reads)) or {'300000': str(len(reads))})
    source = TideSource(include_industry=True)
    assert source._get_industry_map('2026-11-26')['300000'] == '1'
    assert source._get_industry_map('2026-11-26')['300000'] == '1'
    assert source._get_industry_map('2026-11-27')['300000'] == '2'
    source.release_memory()
    assert source._get_industry_map('2026-11-27')['300000'] == '3'


def test_live_pipeline_pkl_reload_never_destroys_model_or_live_amounts(tmp_path):
    """盘中 minute_kline_cache.pkl 多次写盘，TideSource 绝不销毁模型且完整保留实时 raw_amt 并增量补洞。"""
    codes = [f"300{i:03d}" for i in range(12)]
    _write_bidding_snapshot(tmp_path, "20261126", codes)
    day = "2026-11-27"
    d_prev, _ = day_bounds("2026-11-26")
    d_cur, _ = day_bounds(day)
    dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("volume", "f8")]

    init_cache = {
        c: np.array([
            (d_prev + 575 * 60, 9.9, 10.1, 9.8, 10.0, 1000.0),
            (d_cur + 570 * 60, 10.0, 10.2, 10.0, 10.1, 1500.0),
            (d_cur + 573 * 60, 10.1, 10.3, 10.1, 10.2, 1600.0),
        ], dtype=dtype)
        for c in codes
    }
    pkl_path = tmp_path / "minute_kline_cache.pkl"
    _save_cache_pkl(pkl_path, init_cache)

    src = TideSource(root=tmp_path, cache_path=str(pkl_path), include_industry=False)
    now0 = d_cur + 576 * 60 + 20
    _, snap0 = src.refresh(day, now_ts=now0)
    assert snap0 is not None
    model_ref = src.model
    assert model_ref is not None

    # 模拟 09:38 (slot=8) 收到实时帧（先基线后增量），写入精准 raw_amt
    df1 = pd.DataFrame(
        {
            "ticktime": [f"{day} 09:38:10"] * len(codes),
            "trade": [10.30] * len(codes),
            "volume": [10000.0] * len(codes),
            "amount": [103000.0] * len(codes),
        },
        index=codes,
    )
    df1.attrs["trade_date"] = day
    src.refresh(day, frame=df1, now_ts=d_cur + 578 * 60 + 15)

    df2 = pd.DataFrame(
        {
            "ticktime": [f"{day} 09:38:40"] * len(codes),
            "trade": [10.35] * len(codes),
            "volume": [12000.0] * len(codes),
            "amount": [123700.0] * len(codes),
        },
        index=codes,
    )
    df2.attrs["trade_date"] = day
    pkl_path.write_bytes(b'unreadable minute cache')
    _, snap2 = src.refresh(day, frame=df2, now_ts=d_cur + 578 * 60 + 45)
    assert snap2['cache_error'] and snap2['last_live_quote'] == 578 * 60 + 40
    amt_slot8 = float(src.model.raw_amt[8, 0])
    assert abs(amt_slot8 - 20700.0) < 1e-3

    # 模拟后台定时写盘：pkl 增加了 09:35 (slot=5 -> 空洞补齐) 与 09:38 (已有实时报价/额，绝不覆盖)
    updated_cache = {
        c: np.array([
            (d_prev + 575 * 60, 9.9, 10.1, 9.8, 10.0, 1000.0),
            (d_cur + 570 * 60, 10.0, 10.2, 10.0, 10.1, 1500.0),
            (d_cur + 573 * 60, 10.1, 10.3, 10.1, 10.2, 1600.0),
            (d_cur + 575 * 60, 10.2, 10.3, 10.1, 10.25, 1800.0),  # 空洞补齐 -> available 579 (slot=9) or 576? +60s->576(slot=6)
            (d_cur + 578 * 60, 10.25, 10.4, 10.2, 10.32, 2000.0),
            (d_cur + 581 * 60, 10.32, 10.45, 10.3, 10.40, 2100.0),
        ], dtype=dtype)
        for c in codes
    }
    _save_cache_pkl(pkl_path, updated_cache)

    _, snap3 = src.refresh(day, now_ts=d_cur + 583 * 60)
    assert src.model is model_ref  # 绝未销毁重建！
    assert abs(float(src.model.raw_amt[8, 0]) - 20700.0) < 1e-3  # 实盘精准成交额完整保留
    assert src.model.stamps[6, 0] > 0  # 空洞槽已被补齐
    assert not snap3['cache_error'] and snap3['last_live_quote'] == snap2['last_live_quote']


def test_same_minute_multi_frame_accumulates_volume_and_amount():
    """同一分钟内多次快照到达时正确累加差分，且首次基线不灌入全天累计量。"""
    codes = [f"600{i:03d}" for i in range(10)]
    members = {c: (f"股{i}", "半导体") for i, c in enumerate(codes)}
    day = "2026-11-27"
    d_cur, _ = day_bounds(day)
    td = TideDay(day, members, "2026-11-26")
    td.prev_close[:] = 10.0

    def _push(hhmmss, px, vol, amt, now_offset):
        df = pd.DataFrame(
            {"ticktime": [f"{day} {hhmmss}"] * len(codes), "trade": [px] * len(codes), "volume": [vol] * len(codes), "amount": [amt] * len(codes)},
            index=codes,
        )
        df.attrs["trade_date"] = day
        td.import_frame(df, d_cur + now_offset)

    _push("09:36:05", 10.1, 50000.0, 505000.0, 576 * 60 + 6)
    assert np.isnan(td.raw_vol[6, 0])  # 首次见基线不写入全天巨量
    _push("09:36:20", 10.2, 51000.0, 515200.0, 576 * 60 + 21)
    _push("09:36:45", 10.2, 52500.0, 530500.0, 576 * 60 + 46)
    assert abs(float(td.raw_vol[6, 0]) - 2500.0) < 1e-3
    assert abs(float(td.raw_amt[6, 0]) - 25500.0) < 1e-3


def test_tk_memory_cache_provider_zero_disk_read(tmp_path):
    """TK 旁路通过 memory_cache_provider 直连内存 MinuteKlineCache，完全不依赖磁盘 pkl。"""
    codes = [f"300{i:03d}" for i in range(10)]
    _write_bidding_snapshot(tmp_path, "20261126", codes)
    day = "2026-11-27"
    d_prev, _ = day_bounds("2026-11-26")
    d_cur, _ = day_bounds(day)

    mkc = MinuteKlineCache()
    for c in codes:
        arr = np.array([
            (d_prev + 600 * 60, 10.0, 10.1, 9.9, 10.0, 1000.0, 0.0),
            (d_cur + 572 * 60, 10.1, 10.2, 10.0, 10.15, 1200.0, 1200.0),
            (d_cur + 575 * 60, 10.15, 10.3, 10.1, 10.25, 1300.0, 2500.0),
        ], dtype=KLINE_DTYPE)
        mkc._shared_cache[c] = mkc._shared_cache.get(c) or __import__("realtime_data_service").KLineSeries(arr)

    worker = TideV3LiveWorker(
        state_path=tmp_path / "v3_state.json",
        memory_cache_provider=mkc.snapshot_raw_arrays,
        enable_tdx=False,
    )
    worker.source.root = tmp_path
    worker.source.include_industry = False
    worker.source.path = str(tmp_path / "nonexistent_minute_kline_cache.pkl")

    df_live = pd.DataFrame(
        {"ticktime": [f"{day} 09:40:10"] * len(codes), "trade": [10.35] * len(codes), "volume": [5000.0] * len(codes)},
        index=codes,
    )
    df_live.attrs["trade_date"] = day
    worker.run(df_live, d_cur + 580 * 60 + 15, day, {}, None, {})
    assert worker.source.model is not None
    assert worker.source.model.latest >= 10
    assert abs(float(worker.source.model.prev_close[0]) - 10.0) < 1e-4


def test_ats_dialog_revision_gate_skips_redundant_copies(tmp_path):
    """ATS MarketTideDialog 版本号未变时零拷贝跳过 df_provider；新版本到达才提取 _LiveQuoteBatch。"""
    app = _get_qapp()
    codes = [f"300{i:03d}" for i in range(10)]
    members = {c: (f"股{i}", "算力") for i, c in enumerate(codes)}
    td = TideDay("2026-11-27", members, "2026-11-26")
    td.prev_close[:] = 10.0
    td.insert(np.arange(10), np.full(10, int(MINUTES[10]) * 60 + 59), np.full(10, 10.2))
    td.calculate()

    rev_box = [1]
    provider_calls = [0]
    df_live = pd.DataFrame(
        {"ticktime": ["2026-11-27 09:45:10"] * len(codes), "trade": [10.3] * len(codes), "volume": [3000.0] * len(codes)},
        index=codes,
    )

    def _df_prov():
        provider_calls[0] += 1
        return df_live

    src = TideSource(root=tmp_path, include_industry=False, reuse_snapshot_buffers=True)
    src.refresh = lambda *a, **kw: (("2026-11-27",), td.snapshot(reuse_buffers=True))
    dlg = MarketTideDialog(
        parent=None,
        source=src,
        df_provider=_df_prov,
        revision_provider=lambda: rev_box[0],
        config_storage_path=str(tmp_path / "ui.json"),
    )
    dlg.show()
    from PyQt6.QtCore import QThreadPool
    QThreadPool.globalInstance().waitForDone(2000)
    app.processEvents()
    assert dlg.frame is not None
    calls_after_init = provider_calls[0]
    dlg._last_heartbeat_ts = 1e12  # 抑制 15s 心跳窗口
    dlg.refresh()
    assert provider_calls[0] == calls_after_init  # 同版本号 0 拷贝跳过

    rev_box[0] = 2

    def temporarily_unavailable(*_args, **_kwargs):
        raise OSError('temporary tide read error')

    startup_refresh = src.refresh
    src.refresh = temporarily_unavailable
    dlg.refresh()
    QThreadPool.globalInstance().waitForDone(2000)
    app.processEvents()
    assert provider_calls[0] == calls_after_init + 1  # 新版本触发 1 次读取
    assert dlg._last_ingested_rev == 1
    src.refresh = startup_refresh
    dlg.refresh()
    QThreadPool.globalInstance().waitForDone(2000)
    app.processEvents()
    assert dlg._last_ingested_rev == 2 and provider_calls[0] == calls_after_init + 2
    dlg.close()


def test_incremental_calculate_matches_cold_full_and_pingpong_memory_bounded():
    """增量 calculate() 与冷全量结果数值等价，且双缓冲 snapshot 连续更新内存不增长不污染前帧。"""
    n_stk = 60
    members = {f"300{i:03d}": (f"股{i}", f"概念{i % 4}") for i in range(n_stk)}
    td_cold = TideDay("2026-11-27", members, "2026-11-26")
    td_inc = TideDay("2026-11-27", members, "2026-11-26")
    td_cold.prev_close[:] = 10.0
    td_inc.prev_close[:] = 10.0
    idx = np.arange(n_stk, dtype=np.int64)
    rng = np.random.default_rng(7)

    slots = list(range(5, 65, 3))
    for s in slots:
        sec = int(MINUTES[s]) * 60 + 59
        px = 10.0 + (s - 5) * 0.01 + rng.normal(0.0, 0.03, size=n_stk)
        vol = 1000.0 + rng.uniform(0.0, 500.0, size=n_stk)
        amt = px * vol
        td_cold.insert(idx, np.full(n_stk, sec), px, volumes=vol, amounts=amt)
        td_inc.insert(idx, np.full(n_stk, sec), px, volumes=vol, amounts=amt)
        td_inc.calculate()

    td_cold.calculate()
    snap_cold = td_cold.snapshot()
    snap_inc = td_inc.snapshot()
    for key in ("vwap_today", "day_pct", "lift", "vol_ratio", "stock_anomaly", "sector_anomaly", "stock_score"):
        a = snap_cold[key] if key in snap_cold else getattr(td_cold, key)
        b = snap_inc[key] if key in snap_inc else getattr(td_inc, key)
        np.testing.assert_allclose(a[:65], b[:65], rtol=1e-4, atol=1e-4, equal_nan=True)

    # 双缓冲乒乓安全：更新第 68 槽（切换到另一槽缓冲）绝不污染上一帧 snap_prev
    snap_prev = td_inc.snapshot(reuse_buffers=True)
    prev_val_62 = float(snap_prev["prices"][62, 0])
    assert np.isnan(snap_prev["prices"][64, 0])
    td_inc.insert(idx, np.full(n_stk, int(MINUTES[68]) * 60 + 59), np.full(n_stk, 11.68))
    td_inc.calculate()
    snap_next = td_inc.snapshot(reuse_buffers=True)
    assert np.isnan(snap_prev["prices"][64, 0])
    assert np.isfinite(snap_next["prices"][64, 0])
    assert float(snap_prev["prices"][62, 0]) == prev_val_62

    tracemalloc.start()
    mem0, _ = tracemalloc.get_traced_memory()
    for k in range(71, 95, 3):
        td_inc.insert(idx, np.full(n_stk, int(MINUTES[k]) * 60 + 59), np.full(n_stk, 11.0 + k * 0.01))
        td_inc.calculate()
        _ = td_inc.snapshot(reuse_buffers=True)
    mem1, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert (mem1 - mem0) < 2 * 1024 * 1024


def test_mv_anchor_isolation_and_delayed_memory_cache_gap_fill(tmp_path):
    """无 3V/5V 时绝不误触发 bit6(破前高/多日尺)；内存缓存延迟就绪时自动补洞绝不销毁模型。"""
    codes = [f"300{i:03d}" for i in range(10)]
    _write_bidding_snapshot(tmp_path, "20261126", codes)
    day = "2026-11-27"
    d_prev, _ = day_bounds("2026-11-26")
    d_cur, _ = day_bounds(day)

    ready = [False]
    mem_data = {
        c: np.array([
            (d_prev + 600 * 60, 9.8, 12.0, 9.5, 9.9, 1000.0, 0.0),
            (d_cur + 570 * 60, 10.0, 10.2, 9.9, 10.1, 1200.0, 1200.0),
            (d_cur + 573 * 60, 10.1, 10.3, 10.0, 10.2, 1300.0, 2500.0),
        ], dtype=KLINE_DTYPE)
        for c in codes
    }

    src = TideSource(
        root=tmp_path,
        include_industry=False,
        memory_cache_provider=lambda: (mem_data if ready[0] else {}),
    )
    df_live = pd.DataFrame(
        {"ticktime": [f"{day} 09:38:10"] * len(codes), "trade": [10.2] * len(codes), "volume": [3000.0] * len(codes)},
        index=codes,
    )
    df_live.attrs["trade_date"] = day
    _, snap1 = src.refresh(day, frame=df_live, now_ts=d_cur + 578 * 60 + 15)
    assert snap1 is not None
    model_ref = src.model
    # 此时无 3V/5V 且未破前高(未导入前高)，bit6(64) 绝不应被 prev_close 兜底误触发
    assert (int(snap1["stock_anomaly_flags"][snap1["latest"], 0]) & 64) == 0

    # 次帧内存缓存就绪：自动补洞回填 prev_close=9.9 与早盘 09:30(slot=0->available 573 slot=3)，且绝不销毁模型
    ready[0] = True
    df_live2 = pd.DataFrame(
        {"ticktime": [f"{day} 09:39:10"] * len(codes), "trade": [10.45] * len(codes), "volume": [3200.0] * len(codes)},
        index=codes,
    )
    df_live2.attrs["trade_date"] = day
    _, snap2 = src.refresh(day, frame=df_live2, now_ts=d_cur + 579 * 60 + 15)
    assert src.model is model_ref
    assert snap2 is not None
    assert src.model.stamps[4, 0] > 0
    assert abs(float(src.model.vwap_3d[0]) - 9.9) < 1e-4


def test_codex_p1_vol_preferred_over_volume_ratio_and_synthetic_amount_ignored():
    """P1-1: 上游 calc_indicators 把原始量放 vol、量比放 volume、合成额放 amount 时，潮汐优先取 vol 且不把合成额当真实成交额。"""
    from ats.fusion.market_tide import MINUTES, TideDay, _LiveQuoteBatch, _select_live_vol_and_amt
    from ats.fusion.replay import day_bounds

    day = "2026-11-26"
    d_start, _ = day_bounds(day)
    members = {"000001": ("平安银行", "银行"), "000002": ("万科A", "地产")}
    td = TideDay(day, members, "2026-11-25")
    s35 = int(np.flatnonzero(MINUTES == 575)[0])

    df1 = pd.DataFrame(
        {
            "ticktime": [f"{day} 09:35:05"],
            "trade": [10.0],
            "vol": [1000.0],
            "volume": [0.1],
            "vol_ratio": [0.1],
            "amount": [10000.0],
        },
        index=["000001"],
    )
    df2 = pd.DataFrame(
        {
            "ticktime": [f"{day} 09:35:25"],
            "trade": [10.0],
            "vol": [2000.0],
            "volume": [0.2],
            "vol_ratio": [0.2],
            "amount": [20000.0],
        },
        index=["000001"],
    )
    assert td.import_frame(df1, d_start + 575 * 60 + 6) == 1
    assert td.import_frame(df2, d_start + 575 * 60 + 26) == 1
    assert abs(float(td.raw_vol[s35, 0]) - 1000.0) < 1e-3
    assert np.isnan(td.raw_amt[s35, 0])

    # 验证 _select_live_vol_and_amt 对 _LiveQuoteBatch 链路同样生效
    v_col, a_col = _select_live_vol_and_amt(df1.columns)
    assert v_col == "vol"
    assert a_col is None
    batch = _LiveQuoteBatch(
        codes=np.asarray(["000002"]),
        ticktime=np.asarray([f"{day} 09:35:05"], dtype=object),
        price=np.asarray([10.0]),
        trade_date=np.asarray([day], dtype=object),
        volume=np.asarray([1000.0]),
        amount=None,
    )
    batch2 = _LiveQuoteBatch(
        codes=np.asarray(["000002"]),
        ticktime=np.asarray([f"{day} 09:35:25"], dtype=object),
        price=np.asarray([10.0]),
        trade_date=np.asarray([day], dtype=object),
        volume=np.asarray([2000.0]),
        amount=None,
    )
    assert td.import_frame(batch, d_start + 575 * 60 + 6) == 1
    assert td.import_frame(batch2, d_start + 575 * 60 + 26) == 1
    assert abs(float(td.raw_vol[s35, 1]) - 1000.0) < 1e-3
    assert np.isnan(td.raw_amt[s35, 1])


def test_codex_p1_heartbeat_none_keeps_today_model_without_rollback(tmp_path, monkeypatch):
    """P1-2: 默认最新交易日、pkl 仅含昨日时，今日实时帧建模后收到 frame=None 心跳绝不回退昨日或销毁模型。"""
    import pickle
    import time as time_mod
    from datetime import datetime
    from JohnsonUtil import commonTips as cct
    from ats.fusion.market_tide import MINUTES, TideSource
    from ats.fusion.replay import day_bounds

    yday = "2026-11-26"
    today = "2026-11-27"
    y_start, _ = day_bounds(yday)
    t_start, _ = day_bounds(today)

    _write_bidding_snapshot(tmp_path, "20261126", ["000001"])

    dt_y = np.dtype([("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("volume", "f8")])
    arr_y = np.array([(y_start + 570 * 60 + 59, 10.0, 10.1, 9.9, 10.0, 500.0)], dtype=dt_y)
    pkl_path = tmp_path / "minute_kline_cache.pkl"
    _save_cache_pkl(pkl_path, {"000001": arr_y})

    monkeypatch.setattr(cct, "get_last_trade_date", lambda *_a, **_kw: today)
    monkeypatch.setattr(cct, "get_day_istrade_date", lambda d: True)

    src = TideSource(root=tmp_path, cache_path=pkl_path, include_industry=False)
    df1 = pd.DataFrame({"ticktime": [f"{today} 09:35:05"], "trade": [10.0], "volume": [1000.0], "amount": [10000.0]}, index=["000001"])
    df1.attrs["trade_date"] = today
    df2 = pd.DataFrame({"ticktime": [f"{today} 09:35:25"], "trade": [10.0], "volume": [1200.0], "amount": [12000.0]}, index=["000001"])
    df2.attrs["trade_date"] = today

    src.refresh("", frame=df1, now_ts=t_start + 575 * 60 + 6)
    src.refresh("", frame=df2, now_ts=t_start + 575 * 60 + 26)
    model_ref = src.model
    s35 = int(np.flatnonzero(MINUTES == 575)[0])
    assert model_ref.day == today
    assert abs(float(model_ref.raw_amt[s35, 0]) - 2000.0) < 1e-3

    # 发送 frame=None 心跳，绝不回退昨日 yday
    _, snap_hb = src.refresh("", frame=None, force_snapshot=True, now_ts=t_start + 575 * 60 + 40)
    assert src.model is model_ref
    assert src.model.day == today
    assert snap_hb is not None
    assert snap_hb["day"] == today
    assert abs(float(src.model.raw_amt[s35, 0]) - 2000.0) < 1e-3


def test_codex_p1_live_batch_preserves_per_row_trade_date():
    """P1-3: _LiveQuoteBatch 保留逐股 trade_date 数组，昨日报价（仅带 HH:MM:SS）绝不混入今日槽。"""
    from ats.fusion.market_tide import TideDay, _LiveQuoteBatch
    from ats.fusion.replay import day_bounds

    today = "2026-11-27"
    yday = "2026-11-26"
    t_start, _ = day_bounds(today)
    members = {"000001": ("今日股", "银行"), "000002": ("昨日停牌股", "地产")}
    td = TideDay(today, members, yday)

    batch = _LiveQuoteBatch(
        codes=np.asarray(["000001", "000002"]),
        ticktime=np.asarray(["09:35:10", "09:35:10"], dtype=object),
        price=np.asarray([10.5, 9.8]),
        trade_date=np.asarray([today, yday], dtype=object),
    )
    added = td.import_frame(batch, t_start + 575 * 60 + 15)
    assert added == 1
    assert np.isfinite(td.raw[5, 0])
    assert np.isnan(td.raw[5, 1])


def test_codex_p1_out_of_order_frame_does_not_regress_volume_baseline():
    """P1-4: 乱序/迟到帧先被严格单调门禁拦截，绝不回退 _live_cum_vol/_live_cum_amt 导致重复累计。"""
    from ats.fusion.market_tide import MINUTES, TideDay
    from ats.fusion.replay import day_bounds

    day = "2026-11-27"
    d_start, _ = day_bounds(day)
    td = TideDay(day, {"000001": ("平安银行", "银行")}, "2026-11-26")
    s35 = int(np.flatnonzero(MINUTES == 575)[0])

    frames = [
        ("09:35:10", 1000.0, 10000.0, 11),
        ("09:35:20", 1200.0, 12000.0, 21),
        ("09:35:15", 1100.0, 11000.0, 25),  # 迟到乱序旧帧
        ("09:35:30", 1300.0, 13000.0, 31),
    ]
    for tm, vol, amt, now_off in frames:
        df = pd.DataFrame(
            {"ticktime": [f"{day} {tm}"], "trade": [10.0], "volume": [vol], "amount": [amt]},
            index=["000001"],
        )
        td.import_frame(df, d_start + 575 * 60 + now_off)

    assert abs(float(td.raw_vol[s35, 0]) - 300.0) < 1e-3
    assert abs(float(td.raw_amt[s35, 0]) - 3000.0) < 1e-3


def test_codex_p2_tk_frame_signature_detects_middle_row_edit():
    """P2-1: TK _queue_tide_v3_shadow 同一 DataFrame 对象仅改中间行报价与时间时，签名变化不被漏判。"""
    from ats.fusion.replay import day_bounds
    from stock_live_strategy import StockLiveStrategy

    queued = []
    d_start, _ = day_bounds("2026-11-27")

    class _DoneFuture:
        def done(self):
            return True

    class _DummyExec:
        def submit(self, _fn, snap, *_a):
            queued.append(float(snap.loc["000002", "trade"]))
            return _DoneFuture()

    class _DummyWorker:
        def run(self, *_a, **_kw):
            return None

    class _DummyStrategy:
        _is_stopping = False
        _tide_v3_worker = _DummyWorker()
        _tide_v3_future = None
        _tide_v3_submitted = 0.0
        _tide_v3_last_frame_sig = None
        _io_executor = _DummyExec()

        def _get_tide_memory_cache(self):
            return {}

    dummy = _DummyStrategy()
    df = pd.DataFrame(
        {
            "ticktime": ["2026-11-27 09:35:00", "2026-11-27 09:35:00", "2026-11-27 09:35:00"],
            "trade": [10.0, 20.0, 30.0],
            "vol": [100.0, 200.0, 300.0],
        },
        index=["000001", "000002", "000003"],
    )
    t1 = d_start + 575 * 60 + 10
    StockLiveStrategy._queue_tide_v3_shadow(dummy, df, {}, None, {}, t1)
    # 原地只更新中间行并在 12s 冷却后提交
    df.loc["000002", "trade"] = 20.8
    df.loc["000002", "ticktime"] = "2026-11-27 09:35:30"
    StockLiveStrategy._queue_tide_v3_shadow(dummy, df, {}, None, {}, t1 + 15.0)
    assert queued == [20.0, 20.8]

    # 无版本号：两股价格反向移动且总和不变；单独改变盘口数量也必须提交。
    df['ask1'] = [10., 20., 30.]
    df['bid1'] = [9., 19., 29.]
    df['ask1_vol'] = df['bid1_vol'] = 100.
    for step, col in enumerate(('ask1', 'bid1', 'ask1_vol', 'bid1_vol'), start=1):
        StockLiveStrategy._queue_tide_v3_shadow(dummy, df, {}, None, {}, t1 + step * 40)
        before = len(queued)
        df.loc['000001', col] += 1
        df.loc['000002', col] -= 1
        StockLiveStrategy._queue_tide_v3_shadow(dummy, df, {}, None, {}, t1 + step * 40 + 15)
        assert len(queued) == before + 1
        StockLiveStrategy._queue_tide_v3_shadow(dummy, df, {}, None, {}, t1 + step * 40 + 30)
        assert len(queued) == before + 1

    # 无版本号：仅单股 ask1_vol 从 0 -> 200 也不漏触发
    df.loc['000001', 'ask1_vol'] = 0.0
    StockLiveStrategy._queue_tide_v3_shadow(dummy, df, {}, None, {}, t1 + 300)
    before = len(queued)
    df.loc['000001', 'ask1_vol'] = 200.0
    StockLiveStrategy._queue_tide_v3_shadow(dummy, df, {}, None, {}, t1 + 315)
    assert len(queued) == before + 1



def test_codex_p2_memory_cache_growth_and_historical_pkl_gap_fill(tmp_path, monkeypatch):
    """P2-2: 内存缓存增长时持续同步补全；历史日 pkl 增长时同样原地增量补洞至最新 bar 且不销毁模型。"""
    import pickle
    from JohnsonUtil import commonTips as cct
    from ats.fusion.market_tide import MINUTES, TideSource
    from ats.fusion.replay import day_bounds

    day = "2026-11-26"
    d_start, _ = day_bounds(day)
    _write_bidding_snapshot(tmp_path, "20261125", ["000001"])

    dt = np.dtype([("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("volume", "f8"), ("amount", "f8")])
    bars = [
        (d_start + int(MINUTES[k]) * 60 + 59, 10.0, 10.2, 9.9, 10.0 + 0.05 * k, 100.0, 1000.0)
        for k in range(6)
    ]

    monkeypatch.setattr(cct, "get_last_trade_date", lambda *_a, **_kw: day)
    monkeypatch.setattr(cct, "get_day_istrade_date", lambda d: True)

    # 1) 内存缓存从 2 根增长到 6 根（import_cache 含 2m 发布滞后与末尾丢弃，2 根入槽 2，6 根入槽 2..6）
    mem_box = [{"000001": np.array(bars[:2], dtype=dt)}]
    src_mem = TideSource(root=tmp_path, include_industry=False, memory_cache_provider=lambda: mem_box[0])
    src_mem.refresh(day, now_ts=d_start + int(MINUTES[8]) * 60 + 60)
    m_ref = src_mem.model
    assert m_ref.latest == 2
    # 模拟第 2 槽存在实盘累计成交额 5555，后续补全不可覆写
    m_ref.raw_amt[2, 0] = 5555.0
    m_ref.completed_cache_stamps[2, 0] = -1

    mem_box[0] = {"000001": np.array(bars, dtype=dt)}
    src_mem.refresh(day, now_ts=d_start + int(MINUTES[8]) * 60 + 60)
    assert src_mem.model is m_ref
    assert src_mem.model.latest == 6
    assert abs(float(src_mem.model.raw_amt[2, 0]) - 5555.0) < 1e-3

    # 2) 历史日 pkl 从 2 根增长到 6 根（模拟周末查看周五更新）
    pkl_path = tmp_path / "minute_kline_cache.pkl"
    _save_cache_pkl(pkl_path, {"000001": np.array(bars[:2], dtype=dt)})
    src_hist = TideSource(root=tmp_path, cache_path=pkl_path, include_industry=False)
    src_hist.refresh(day, now_ts=d_start + int(MINUTES[10]) * 60 + 60)
    h_ref = src_hist.model
    assert h_ref.latest == 2

    _save_cache_pkl(pkl_path, {"000001": np.array(bars, dtype=dt)})
    src_hist.refresh(day, now_ts=d_start + int(MINUTES[10]) * 60 + 60)
    assert src_hist.model is h_ref
    assert src_hist.model.latest == 6


def test_codex_p2_snapshot_lease_prevents_overwrite_while_held():
    """P2-3: _SnapshotLease 弱引用租约保障 UI 仍持有旧快照时，后续连续发布绝不原地覆写其底层矩阵。"""
    import gc
    from ats.fusion.market_tide import MINUTES, TideDay
    from ats.fusion.replay import day_bounds

    day = "2026-11-26"
    d_start, _ = day_bounds(day)
    td = TideDay(day, {"000001": ("平安银行", "银行")}, "2026-11-25")

    td.insert(np.asarray([0]), np.asarray([int(MINUTES[0]) * 60 + 59]), np.asarray([10.0]))
    td.calculate()
    snap_v1 = td.snapshot(reuse_buffers=True)
    v1_ver = snap_v1["version"]
    assert abs(float(snap_v1["prices"][0, 0]) - 10.0) < 1e-4

    for k in range(1, 4):
        td.insert(np.asarray([0]), np.asarray([int(MINUTES[k]) * 60 + 59]), np.asarray([10.0 + k]))
        td.calculate()
        _ = td.snapshot(reuse_buffers=True)

    # 旧快照仍被持有期间，version=1 且其底层价格矩阵绝未被覆盖为 12/13
    assert snap_v1["version"] == v1_ver
    assert abs(float(snap_v1["prices"][0, 0]) - 10.0) < 1e-4
    assert np.isnan(snap_v1["prices"][1, 0])

    # 释放旧快照后可恢复双槽乒乓复用
    del snap_v1
    gc.collect()
    td.insert(np.asarray([0]), np.asarray([int(MINUTES[4]) * 60 + 59]), np.asarray([14.0]))
    td.calculate()
    snap_v5 = td.snapshot(reuse_buffers=True)
    assert abs(float(snap_v5["prices"][4, 0]) - 14.0) < 1e-4




def test_codex_followup_amount_yuan_with_vol_ratio_and_subset():
    """P1-1 复核：vol_ratio 与 amount_yuan 共存时保留真实金额，且 _extract_frame_subset 保留 amount_yuan。"""
    from ats.fusion.market_tide import _extract_frame_subset, _select_live_vol_and_amt

    df = pd.DataFrame(
        {
            "ticktime": ["09:35:05"],
            "trade": [10.0],
            "vol": [200.0],
            "volume": [1.5],
            "vol_ratio": [1.5],
            "amount": [2000.0],
            "amount_yuan": [2000.0],
        },
        index=["000001"],
    )
    vol_col, amt_col = _select_live_vol_and_amt(df)
    assert vol_col == "vol"
    assert amt_col == "amount_yuan"
    sub = _extract_frame_subset(df)
    assert "amount_yuan" in sub.columns
    assert "vol_ratio" in sub.columns


def test_codex_followup_invalid_price_does_not_advance_last_sec():
    """P1-4 复核：价格无效的帧不推进 _live_last_sec，同秒修正帧与后续增量均可正常入槽。"""
    from ats.fusion.market_tide import MINUTES, TideDay
    from ats.fusion.replay import day_bounds

    day = "2026-11-27"
    t_start, _ = day_bounds(day)
    td = TideDay(day, {"000001": ("测试", "银行")}, "2026-11-26")
    s35 = int(np.where(MINUTES == 575)[0][0])

    df1 = pd.DataFrame({"ticktime": ["09:35:05"], "trade_date": [day], "trade": [10.0], "vol": [1000.0], "amount_yuan": [10000.0]}, index=["000001"])
    assert td.import_frame(df1, t_start + 575 * 60 + 6) == 1

    df_bad = pd.DataFrame({"ticktime": ["09:35:10"], "trade_date": [day], "trade": [np.nan], "vol": [1200.0], "amount_yuan": [12000.0]}, index=["000001"])
    assert td.import_frame(df_bad, t_start + 575 * 60 + 11) == 0

    df_fix = pd.DataFrame({"ticktime": ["09:35:10"], "trade_date": [day], "trade": [10.2], "vol": [1200.0], "amount_yuan": [12000.0]}, index=["000001"])
    assert td.import_frame(df_fix, t_start + 575 * 60 + 12) == 1

    df3 = pd.DataFrame({"ticktime": ["09:35:20"], "trade_date": [day], "trade": [10.3], "vol": [1300.0], "amount_yuan": [13000.0]}, index=["000001"])
    assert td.import_frame(df3, t_start + 575 * 60 + 21) == 1
    assert abs(float(td.raw_vol[s35, 0]) - 300.0) < 1e-3


def test_codex_followup_cache_rolling_sig_and_completed_stamps():
    """P2-2 复核：等长滚动缓存签名可识别；先导实时帧再补缓存时 completed_cache_stamps 正确落盘。"""
    from ats.fusion.market_tide import MINUTES, TideDay, _cache_growth_sig
    from ats.fusion.replay import day_bounds

    day = "2026-11-27"
    t_start, _ = day_bounds(day)
    dtype = np.dtype([("time", "<i8"), ("open", "<f8"), ("high", "<f8"), ("low", "<f8"), ("close", "<f8"), ("volume", "<f8"), ("amount_yuan", "<f8")])
    arr1 = np.array([(t_start + 575 * 60, 10.0, 10.1, 9.9, 10.0, 100.0, 1000.0), (t_start + 576 * 60, 10.0, 10.2, 10.0, 10.1, 100.0, 1000.0)], dtype=dtype)
    arr2 = np.array([(t_start + 576 * 60, 10.0, 10.2, 10.0, 10.1, 100.0, 1000.0), (t_start + 577 * 60, 10.1, 10.3, 10.1, 10.2, 100.0, 1000.0)], dtype=dtype)
    assert _cache_growth_sig({"000001": arr1}) != _cache_growth_sig({"000001": arr2})

    td = TideDay(day, {"000001": ("测试", "银行")}, "2026-11-26")
    s35 = int(np.where(MINUTES == 575)[0][0])
    df_rt = pd.DataFrame({"ticktime": ["09:35:59"], "trade_date": [day], "trade": [10.0], "vol": [100.0], "amount_yuan": [1000.0]}, index=["000001"])
    td.import_frame(df_rt, t_start + 576 * 60)
    assert td.completed_cache_stamps[s35, 0] < 0
    td.import_cache({"000001": arr1}, gap_fill_only=True)
    assert np.any(td.completed_cache_stamps[:, 0] >= 0)


def test_codex_followup_v3_prior_recovers_after_history_backfill():
    """V3 复核：首次缺历史缓存空资格后，补入两天有效历史，同一工作流可恢复资格。"""
    from ats.fusion.market_tide import TideDay
    from ats.fusion.replay import day_bounds
    from ats.fusion.tide_v3_shadow import TideV3Workflow

    day = "2026-11-27"
    t_start, _ = day_bounds(day)
    td = TideDay(day, {"000001": ("测试", "银行")}, "2026-11-26")
    wf = TideV3Workflow()
    d0, prof0 = wf._prior(td, {}, 0)
    assert d0 is False and len(prof0) == 0

    d2, _ = day_bounds("2026-11-25")
    d1, _ = day_bounds("2026-11-26")
    dtype = np.dtype([("time", "<i8"), ("open", "<f8"), ("high", "<f8"), ("low", "<f8"), ("close", "<f8"), ("volume", "<f8"), ("amount_yuan", "<f8")])
    bars = np.array(
        [
            (d2 + 575 * 60, 10.0, 10.0, 10.0, 10.0, 100.0, 1000.0),
            (d2 + 576 * 60, 10.0, 10.0, 10.0, 10.0, 100.0, 1000.0),
            (d1 + 575 * 60, 10.5, 10.5, 10.5, 10.5, 100.0, 1050.0),
            (d1 + 576 * 60, 10.5, 10.5, 10.5, 10.5, 100.0, 1050.0),
        ],
        dtype=dtype,
    )
    d0_new, prof_new = wf._prior(td, {"000001": bars}, 0)
    assert d0_new is True and len(prof_new) == 2


def test_tide_packet_date_conflict_uses_quote_date_through_heartbeat(tmp_path):
    from types import SimpleNamespace

    day, previous = '2026-11-27', '2026-11-26'
    start, _ = day_bounds(day)
    yesterday, _ = day_bounds(previous)
    codes = ['000001', '000002']
    for stamp in ('20261125', '20261126'):
        _write_bidding_snapshot(tmp_path, stamp, codes)
    bars = np.array([(yesterday + m * 60, 10.) for m in (570, 571, 572)],
                    dtype=[('time', 'i8'), ('close', 'f8')])
    path = tmp_path / 'minute.pkl'
    _save_cache_pkl(path, {code: bars for code in codes})
    for use_batch in (False, True):
        source = TideSource(root=tmp_path, cache_path=path, include_industry=False, include_signals=False)
        now = start + 575 * 60 + 30
        source.refresh('', now_ts=now)
        prior_model = source.model
        frame = pd.DataFrame({'ticktime': [previous + ' 14:58:10'] * 2, 'trade': 10.}, index=codes)
        frame.attrs['trade_date'] = day
        host = SimpleNamespace(_df_provider=lambda: frame)
        def deliver():
            payload = MarketTideDialog._read_host_df(host) if use_batch else frame
            return source.refresh('', payload, now_ts=now)
        dates, _ = deliver()
        assert dates == (previous,)
        dates, _ = source.refresh('', now_ts=now + 15)
        assert source.model is prior_model and prior_model.latest >= 0 and dates == (previous,)
        frame.loc[codes[1], 'ticktime'] = '09:35:10'
        frame['dt'] = [previous, previous]
        dates, _ = deliver()
        assert dates == (previous,)
        del frame['dt']
        frame.attrs['_ipc_quote_trade_date'] = None  # IPC 仅填充了接收日期
        frame.loc[codes[1], 'ticktime'] = '09:35:10.123456'
        dates, _ = deliver()
        assert dates == (previous,)
        frame.loc[codes[1], 'ticktime'] = day + ' 09:35:10'
        frame['ticktime'] = pd.to_datetime(frame['ticktime'])
        dates, _ = deliver()
        assert dates[0] == day and source.model.day == day
        assert np.isnan(source.model.raw[5, 0]) and source.model.raw[5, 1] == 10.
        current_model = source.model
        source.refresh('', now_ts=now + 15)
        assert source.model is current_model


def test_tide_final_auction_is_visible_before_the_first_continuous_slot(tmp_path):
    from PyQt6.QtCore import QThreadPool
    from PyQt6.QtTest import QTest

    app = _get_qapp()
    day = '2026-11-27'
    start, _ = day_bounds(day)
    codes = ['000001', '000002']
    _write_bidding_snapshot(tmp_path, '20261126', codes)
    src = TideSource(root=tmp_path, include_industry=False, include_signals=False,
                     cache_path=tmp_path / 'absent.pkl')
    quotes = pd.DataFrame({'ticktime': [day + ' 09:25:10'] * 2, 'trade': [10., 11.],
                           'last_close': [9.9, 10.9]}, index=codes)
    now = start + 565 * 60 + 11
    revision = 1
    refresh = src.refresh
    src.refresh = lambda *args, **kwargs: refresh(*args, now_ts=now, **kwargs)
    dlg = MarketTideDialog(source=src, df_provider=lambda: quotes,
                           revision_provider=lambda: revision,
                           config_storage_path=str(tmp_path / 'ui.json'))
    try:
        dlg.show()
        assert QThreadPool.globalInstance().waitForDone(3000)
        app.processEvents()
        auction = dlg.frame
        assert '09:25:10' in dlg.status.text()
        assert auction['auction_quote'] == (565 * 60 + 10, 2)
        assert auction['latest'] == 0 and auction['sample_minutes'] == 1
        assert auction['last_live_quote'] == 565 * 60 + 10
        assert dlg.clock.text() == '09:25 竞价'

        for minute, slot in ((570, 0), (571, 1)):
            now = start + minute * 60 + 6
            quotes['ticktime'] = f'{day} 09:{minute % 60:02d}:05'
            revision += 1
            dlg.on_ipc_frame_updated(revision)
            QTest.qWait(250)
            assert QThreadPool.globalInstance().waitForDone(3000)
            app.processEvents()
            assert dlg.slider.value() == dlg.frame['latest'] == slot
            assert dlg.frame['sample_minutes'] == slot + 1
            assert dlg.frame['last_live_quote'] == minute * 60 + 5
    finally:
        dlg.close()


def test_long_sleep_interval_5m_10m_continuity_no_nan_gaps():
    """验证采集周期为 5m/10m 及午休后 13:01/13:03 无新报价时，heat/heat_smooth/day_pct/vwap_bias 连续不断层。"""
    from ats.fusion.market_tide import MINUTES, SPLIT, TideDay

    day = "2026-11-27"
    members = {f"600{i:03d}": (f"测试{i}", "半导体") for i in range(12)}
    td = TideDay(day, members, "2026-11-26")
    td.prev_close[:] = 10.0
    idx = np.arange(12)

    # 模拟 10m 采集周期：09:35(slot 5), 09:45(slot 15), 09:55(slot 25), 11:25(slot 115), 13:05(slot 125)
    for slot, price in ((5, 10.1), (15, 10.2), (25, 10.35), (115, 10.5), (125, 10.6)):
        td.insert(idx, np.full(12, int(MINUTES[slot]) * 60 + 59), np.full(12, price))
    td.calculate()

    # 从 slot 5 到 slot 125 期间，day_pct / tide_level 连续无 NaN；从首个有效 5m 动能(slot 15)起 heat / heat_smooth 连续无 NaN
    for s in range(5, 126):
        assert np.isfinite(td.day_pct[s, 0]), f"day_pct NaN at slot {s}"
        assert np.isfinite(td.tide_level[s, 0]), f"tide_level NaN at slot {s}"
        if s >= 15:
            assert np.isfinite(td.heat[s, 0]), f"heat NaN at slot {s}"
            assert np.isfinite(td.heat_smooth[s, 0]), f"heat_smooth NaN at slot {s}"

    # 特别验证午休后 13:01(SPLIT+1) 与 13:03(SPLIT+3) 即使无新报价也沿用上一有效动能值
    assert np.isfinite(td.heat_smooth[SPLIT + 1, 0])
    assert np.isfinite(td.heat_smooth[SPLIT + 3, 0])


def test_tide_opening_0925_to_0935_immediate_data_without_10m_delay(tmp_path):
    """验证 09:25 集合竞价缓存底价 -> 09:30 首分钟即刻出数 -> 09:31 成面 -> 09:35 无缝衔接，不再拖到 09:36/09:40。"""
    from PyQt6.QtCore import QThreadPool
    from PyQt6.QtTest import QTest

    app = _get_qapp()
    day = '2026-11-27'
    start, _ = day_bounds(day)
    codes = [f'300{i:03d}' for i in range(12)]
    _write_bidding_snapshot(tmp_path, '20261126', codes)
    src = TideSource(root=tmp_path, include_industry=False, include_signals=False,
                     cache_path=tmp_path / 'absent.pkl')
    quotes = pd.DataFrame({
        'ticktime': [day + ' 09:25:10'] * len(codes),
        'trade': [10.20 + 0.02 * i for i in range(len(codes))],
        'open': [10.20 + 0.02 * i for i in range(len(codes))],
        'low': [10.20 + 0.02 * i for i in range(len(codes))],
        'last_close': [10.0] * len(codes),
        'vol': [1000.0] * len(codes),
        'amount': [10200.0] * len(codes),
    }, index=codes)

    now = start + 565 * 60 + 12  # 09:25:12
    revision = 1
    orig_refresh = src.refresh
    src.refresh = lambda *args, **kwargs: orig_refresh(*args, now_ts=now, **kwargs)

    dlg = MarketTideDialog(source=src, df_provider=lambda: quotes,
                           revision_provider=lambda: revision,
                           config_storage_path=str(tmp_path / 'ui.json'))
    try:
        dlg.show()
        assert QThreadPool.globalInstance().waitForDone(3000)
        app.processEvents()
        f_auc = dlg.frame
        assert f_auc['latest'] == 0
        assert int(f_auc['market_valid'][0]) == 12
        assert np.all(np.isfinite(f_auc['day_pct'][0]))
        assert np.all(np.isfinite(f_auc['tide_level'][0]))
        assert len(dlg.top.rows) > 0
        assert dlg.clock.text() == '09:25 竞价'
        assert '09:25:10' in dlg.status.text()

        # 09:30:05 仅前 3 只股票产生连续竞价新成交，其余 9 只仍停留在 09:25:10
        now = start + 570 * 60 + 5
        ticks_0930 = [day + ' 09:30:05'] * 3 + [day + ' 09:25:10'] * 9
        quotes['ticktime'] = ticks_0930
        quotes.iloc[:3, quotes.columns.get_loc('trade')] = [10.35, 10.38, 10.40]
        quotes.iloc[:3, quotes.columns.get_loc('vol')] = [1500.0, 1600.0, 1700.0]
        quotes.iloc[:3, quotes.columns.get_loc('amount')] = [15375.0, 16448.0, 17520.0]
        revision += 1
        dlg.on_ipc_frame_updated(revision)
        QTest.qWait(250)
        assert QThreadPool.globalInstance().waitForDone(3000)
        app.processEvents()

        f0 = dlg.frame
        assert f0['latest'] == 0
        assert int(f0['market_valid'][0]) == 12
        assert np.all(np.isfinite(f0['day_pct'][0]))
        assert np.all(np.isfinite(f0['vwap_bias'][0]))
        assert np.all(np.isfinite(f0['tide_level'][0]))
        assert len(dlg.top.rows) > 0

        # 09:31:05 全部进入第 2 槽，短窗 heat[1] 与 3D 地形面片立即就绪
        now = start + 571 * 60 + 5
        quotes['ticktime'] = [day + ' 09:31:05'] * len(codes)
        quotes['trade'] = [10.30 + 0.03 * i for i in range(len(codes))]
        quotes['vol'] = [2200.0] * len(codes)
        quotes['amount'] = [22800.0] * len(codes)
        revision += 1
        dlg.on_ipc_frame_updated(revision)
        QTest.qWait(250)
        assert QThreadPool.globalInstance().waitForDone(3000)
        app.processEvents()

        f1 = dlg.frame
        assert f1['latest'] == 1
        assert np.all(np.isfinite(f1['heat'][1]))
        assert np.all(np.isfinite(f1['vwap_bias'][1]))
        assert np.all(np.isfinite(f1['tide_level'][1]))

        # 09:35:05 正常衔接 WINDOW=5 窗口
        now = start + 575 * 60 + 5
        quotes['ticktime'] = [day + ' 09:35:05'] * len(codes)
        quotes['trade'] = [10.42 + 0.03 * i for i in range(len(codes))]
        quotes['vol'] = [3500.0] * len(codes)
        quotes['amount'] = [36800.0] * len(codes)
        revision += 1
        dlg.on_ipc_frame_updated(revision)
        QTest.qWait(250)
        assert QThreadPool.globalInstance().waitForDone(3000)
        app.processEvents()

        f5 = dlg.frame
        assert f5['latest'] == 5
        assert np.all(np.isfinite(f5['heat'][5]))
        assert np.all(np.isfinite(f5['accel'][5]))
    finally:
        dlg.close()
