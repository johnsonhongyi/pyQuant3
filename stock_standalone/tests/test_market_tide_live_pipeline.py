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
    _, snap2 = src.refresh(day, frame=df2, now_ts=d_cur + 578 * 60 + 45)
    assert snap2 is not None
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
    assert snap3 is not None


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
    dlg.refresh()
    QThreadPool.globalInstance().waitForDone(2000)
    app.processEvents()
    assert provider_calls[0] == calls_after_init + 1  # 新版本触发 1 次读取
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

