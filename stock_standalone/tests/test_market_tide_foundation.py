# -*- coding: utf-8 -*-
import gzip
import json
import pickle
import time

import numpy as np
import pandas as pd

from ats.fusion.market_tide import MINUTES, TideDay, TideSource, read_prev_anchors
from ats.fusion.replay import day_bounds


def _make_members(n=12):
    members = {}
    for i in range(n):
        code = f"300{i:03d}"
        # 故意混入宽基标签（深股通/融资融券）与有效题材标签（CPO）
        members[code] = (f"测试{i}", "深股通;融资融券;CPO")
    return members


def _write_bidding_snapshot(root, day_stamp, codes):
    snap_dir = root / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "data_date": f"{day_stamp[:4]}-{day_stamp[4:6]}-{day_stamp[6:]}",
        "meta_cols": {
            "code": codes,
            "n": [f"股{c}" for c in codes],
            "c": ["深股通;融资融券;CPO" for _ in codes],
            "lc": [10.0 + i * 0.5 for i in range(len(codes))],
            "lh": [10.5 + i * 0.5 for i in range(len(codes))],
            "ll": [9.6 + i * 0.5 for i in range(len(codes))],
        },
    }
    p = snap_dir / f"bidding_{day_stamp}.json.gz"
    p.write_bytes(gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8")))
    return p


def test_tide_day_filters_broad_concepts_and_splits_industry():
    members = _make_members(10)
    ind_map = {f"300{i:03d}": "通信-通信设备" for i in range(10)}
    td = TideDay("2026-11-26", members, "2026-11-25", industry_map=ind_map)

    assert "深股通" not in td.sectors
    assert "融资融券" not in td.sectors
    assert "CPO" in td.sectors
    assert "[行业]通信-通信设备" in td.sectors

    idx_cpo = td.sectors.index("CPO")
    idx_ind = td.sectors.index("[行业]通信-通信设备")
    assert td.sector_kinds[idx_cpo] == "concept"
    assert td.sector_kinds[idx_ind] == "industry"


def test_tide_day_clears_stale_values_when_market_coverage_drops():
    members = _make_members(10)
    td = TideDay("2026-11-26", members, "2026-11-25")
    # slot 10 (09:40) 全员有报价，slot 5 (09:35) 为基准
    s5 = int(MINUTES[5]) * 60 + 59
    s10 = int(MINUTES[10]) * 60 + 59
    idx_all = np.arange(10)
    td.insert(idx_all, np.full(10, s5), np.full(10, 10.0))
    td.insert(idx_all, np.full(10, s10), np.full(10, 10.3))
    assert td.calculate() is True
    cpo_idx = td.sectors.index("CPO")
    assert np.isfinite(td.heat[10, cpo_idx])

    # 在 slot 15 构造仅 2 只股票的基准并随后在 slot 20 制造覆盖跌破最小市场门槛，
    # 且先人为污染 slot 20 的 heat/breadth，验证 calculate 会显式清空为 NaN
    td.heat[20, cpo_idx] = 9.99
    td.breadth[20, cpo_idx] = 88.0
    s15 = int(MINUTES[15]) * 60 + 59
    s20 = int(MINUTES[20]) * 60 + 59
    td.insert(np.array([0, 1]), np.array([s15, s15]), np.array([10.0, 10.0]))
    td.insert(np.array([0, 1]), np.array([s20, s20]), np.array([10.2, 10.2]))
    td.calculate()
    assert np.isnan(td.heat[20, cpo_idx])
    assert np.isnan(td.breadth[20, cpo_idx])
    assert td.count[20, cpo_idx] == 0


def test_tide_source_handles_day_switch_in_place_frame_and_cache_amounts(tmp_path):
    codes = [f"300{i:03d}" for i in range(10)]
    _write_bidding_snapshot(tmp_path, "20261124", codes)
    _write_bidding_snapshot(tmp_path, "20261125", codes)

    anchors = read_prev_anchors(tmp_path, "2026-11-26")
    assert anchors["300000"]["prev_low"] == 9.6

    # 构建两天分钟缓存，含 1 笔非法量纲成交额（第 1 根 572m -> 发布至 576m 即 slot=6）与多笔合法成交额（间隔 3m，滞后 60s <= MAX_AGE 300）
    dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("volume", "f8"), ("amount", "f8")]
    d1_start, _ = day_bounds("2026-11-25")
    d2_start, _ = day_bounds("2026-11-26")
    cache_data = {}
    for i, c in enumerate(codes):
        rows = [
            (d1_start + 572 * 60, 10.0, 10.1, 9.9, 10.0, 1000.0, 10000.0),
            (d1_start + 575 * 60, 10.0, 10.2, 9.9, 10.1, 1200.0, 12120.0),
            (d1_start + 578 * 60, 10.1, 10.3, 10.0, 10.2, 1300.0, 13260.0),
            (d1_start + 581 * 60, 10.2, 10.4, 10.1, 10.3, 1400.0, 14420.0),
            (d2_start + 572 * 60, 10.2, 10.3, 10.1, 10.2, 1000.0, 999999.0),  # 非法量纲：单价~1000，发布到 576m (slot=6)
            (d2_start + 575 * 60, 10.2, 10.5, 10.1, 10.4, 1500.0, 15600.0),   # 合法：15600/1500=10.4，发布到 579m (slot=9)
            (d2_start + 578 * 60, 10.4, 10.6, 10.3, 10.5, 1600.0, 16800.0),
            (d2_start + 581 * 60, 10.5, 10.7, 10.4, 10.6, 1700.0, 18020.0),
        ]
        cache_data[c] = np.array(rows, dtype=dtype)
    cache_file = tmp_path / "minute_kline_cache.pkl"
    with open(cache_file, "wb") as f:
        pickle.dump({"data": cache_data}, f)

    src = TideSource(root=tmp_path, cache_path=str(cache_file), include_industry=False)
    days, snap1 = src.refresh("2026-11-26")
    assert "2026-11-26" in days and "2026-11-25" in days
    assert snap1 is not None and snap1["version"] >= 1
    # 校验 572m bar 发布至 576m (slot=6)：导入成交量 1000，非法额被置为 NaN；575m bar 发布至 579m (slot=9)：保留合法额 15600
    assert snap1["volumes"][6, 0] == 1000.0
    assert np.isnan(snap1["amounts"][6, 0])
    assert snap1["amounts"][9, 0] == 15600.0

    # 快速切日：26 -> 25 -> 26（带 force_snapshot=True），绝不能返回 None 空屏
    _, snap_25 = src.refresh("2026-11-25", force_snapshot=True)
    assert snap_25 is not None and snap_25["day"] == "2026-11-25"
    _, snap_back = src.refresh("2026-11-26", force_snapshot=True)
    assert snap_back is not None and snap_back["day"] == "2026-11-26"

    # 验证宿主原地修改同一个 DataFrame 对象引用时，TideSource 仍能吸收新报价
    today_str = time.strftime("%Y-%m-%d")
    _write_bidding_snapshot(tmp_path, "20261126", codes)
    now_t = time.localtime()
    # 只要在连续竞价内或构造一个落在当天 10:00 的时间戳（且 <= now）
    t0_ts = day_bounds(today_str)[0] + 600 * 60  # 10:00:00
    if t0_ts <= time.time():
        df_live = pd.DataFrame(
            {
                "ticktime": [f"{today_str} 10:00:10"] * len(codes),
                "trade": [10.5] * len(codes),
                "volume": [2000.0] * len(codes),
            },
            index=codes,
        )
        df_live.attrs["trade_date"] = today_str
        src.refresh(today_str, frame=df_live, force_snapshot=True)
        # 原地修改同一 df_live 对象
        df_live["ticktime"] = f"{today_str} 10:05:10"
        df_live["trade"] = 10.8
        _, snap_live2 = src.refresh(today_str, frame=df_live)
        assert snap_live2 is not None
        assert snap_live2["live"] >= len(codes) * 2
