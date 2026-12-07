# -*- coding: utf-8 -*-
import gzip
import json
import pickle

import numpy as np
import pandas as pd

from ats.fusion.market_tide import MINUTES, TideDay, TideSource, read_prev_anchors
from ats.fusion.replay import day_bounds
from ats.fusion.tide_discovery import TideSignalSource, discovery_rank, recent_launches, signal_at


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


def test_discovery_prefix_and_frozen_wave_survive_later_break():
    members = {f'300{i:03d}': (str(i), '主线' if i < 10 else '对照') for i in range(20)}
    tide = TideDay('2026-11-27', members, '2026-11-26')
    tide.prev_close[:] = 10
    ids = np.arange(20)

    def put(slot, leader_price, peer_price):
        quotes = np.r_[leader_price, np.full(9, peer_price), np.full(10, 10)]
        tide.insert(ids, np.full(20, int(MINUTES[slot]) * 60 + 59), quotes, volumes=np.full(20, 1000.0))

    for slot, lead, peer in ((5, 10.01, 10.01), (8, 10.30, 10.20), (11, 10.38, 10.28), (14, 10.42, 10.32)):
        put(slot, lead, peer)
    tide.calculate()
    prefix = tide.snapshot()
    assert prefix['stock_first'][14, 0] == 8
    assert recent_launches(prefix, 8)[0]
    assert not recent_launches(prefix, 14)[0]
    put(17, 9.75, 10.35)
    tide.calculate()
    final = tide.snapshot()
    for field in ('stock_score', 'stock_first', 'stock_phase', 'stock_support', 'stock_trigger',
                  'stock_setup_vwap', 'stock_structure', 'stock_timing', 'stock_tier',
                  'sector_score', 'sector_phase', 'sector_first', 'sector_structure', 'sector_timing',
                  'sector_tier', 'sector_lead', 'sector_follow'):
        np.testing.assert_array_equal(prefix[field][:15], final[field][:15])
    assert final['stock_phase'][17, 0] == 4
    assert final['stock_first'][17, 0] == 8
    assert final['stock_trigger'][17, 0] == prefix['stock_trigger'][14, 0]


def test_discovery_prefers_fresh_relative_acceleration_and_confirmed_pullback():
    members = {f'600{i:03d}': (str(i), '主线' if i < 10 else '对照') for i in range(24)}
    tide = TideDay('2026-11-27', members, '2026-11-26')
    tide.prev_close[:] = 10
    ids = np.arange(len(members))
    schedule = ((5, 10.0), (8, 10.0), (22, 10.0), (25, 10.0), (28, 10.0), (31, 10.0), (34, 10.13),
                (37, 10.21), (40, 10.09), (43, 10.115), (46, 10.125))
    for slot, lead in schedule:
        quotes = np.r_[10.99, lead, np.full(8, 10 + (lead - 10) * 0.65), np.full(14, 10)]
        tide.insert(ids, np.full(len(ids), int(MINUTES[slot]) * 60 + 59), quotes,
                    volumes=np.full(len(ids), 1000.0))
    tide.calculate()
    d = tide.snapshot()
    assert d['day_pct_stock'][34, 0] > d['day_pct_stock'][34, 1]
    assert d['stock_tier'][34, 0] == 4 and d['stock_tier'][34, 1] == 1
    assert np.argmax(discovery_rank(d, 'stock', 34, np.array([0, 1]))) == 1
    assert d['stock_tier'][40, 1] == 6
    assert d['stock_tier'][46, 1] == 2
    assert d['stock_tier'][44, 1] == d['stock_tier'][43, 1]


def test_signal_projection_excludes_future_replay_and_keeps_same_time_protection(tmp_path):
    day = '2026-11-27'
    start, end = day_bounds(day)
    ts = start + int(MINUTES[8]) * 60 + 1
    spool = tmp_path / 'logs' / 'signal_tracking' / 'spool'
    spool.mkdir(parents=True)
    events = [
        dict(event_id='entry', code='300001', priority_tier='P1_ACTION', source='TK'),
        dict(event_id='exit', code='300001', priority_tier='P0_PROTECT', source='TK'),
        dict(event_id='replay', code='300002', priority_tier='P1_ACTION', source='backfill_replay'),
        dict(event_id='shadow', code='300003', priority_tier='P1_ACTION', source='v3_strategy'),
    ]
    file = spool / f'spool_tk_{day}.jsonl'
    file.write_text(''.join(json.dumps(dict(event, ts=ts, trade_date=day)) + '\n' for event in events), encoding='utf-8')
    source = TideSignalSource()
    projected = source.read(tmp_path, day, end)
    frame = dict(start=start, minutes=MINUTES, signals=projected)
    assert source.read(tmp_path, day, end) is projected
    assert signal_at(frame, 7, '300001') is None
    assert signal_at(frame, 8, '300001')[2] == 'P0_PROTECT'
    assert signal_at(frame, 8, '300002') is None
    assert signal_at(frame, 8, '300003')[2] == 'SHADOW'
    assert signal_at(frame, 13, '300001') is None
    assert file.is_file()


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
    # 先人为污染 slot 20 的 heat/breadth，
    # 验证 calculate 会覆盖脏值 9.99 并显式清空未满足门槛的 breadth/count
    td.heat[20, cpo_idx] = 9.99
    td.breadth[20, cpo_idx] = 88.0
    s15 = int(MINUTES[15]) * 60 + 59
    s20 = int(MINUTES[20]) * 60 + 59
    td.insert(np.array([0, 1]), np.array([s15, s15]), np.array([10.0, 10.0]))
    td.insert(np.array([0, 1]), np.array([s20, s20]), np.array([10.2, 10.2]))
    td.calculate()
    assert td.heat[20, cpo_idx] != 9.99
    assert np.isclose(td.heat[20, cpo_idx], td.heat[10, cpo_idx])
    assert np.isnan(td.breadth[20, cpo_idx])
    assert td.count[20, cpo_idx] == 0


def test_tide_source_handles_day_switch_in_place_frame_and_cache_amounts(tmp_path):
    codes = [f"300{i:03d}" for i in range(10)]
    _write_bidding_snapshot(tmp_path, "20261124", codes)
    _write_bidding_snapshot(tmp_path, "20261125", codes)

    anchors = read_prev_anchors(tmp_path, "2026-11-26")
    assert anchors == {}  # 快照中 lc/lh/ll 属于快照日期，不是目标日的前日行情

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
    today_str = "2026-11-27"
    _write_bidding_snapshot(tmp_path, "20261126", codes)
    t0_ts = day_bounds(today_str)[0] + 600 * 60  # 10:00:00
    df_live = pd.DataFrame(
        {"ticktime": [f"{today_str} 10:00:10"] * len(codes), "trade": [10.5] * len(codes),
         "volume": [2000.0] * len(codes)},
        index=codes,
    )
    df_live.attrs["trade_date"] = today_str
    src.refresh(today_str, frame=df_live, force_snapshot=True, now_ts=t0_ts + 11)
    df_live["ticktime"] = f"{today_str} 10:05:10"
    df_live["trade"] = 10.8
    _, snap_live2 = src.refresh(today_str, frame=df_live, now_ts=t0_ts + 311)
    assert snap_live2 is not None
    assert snap_live2["live"] >= len(codes) * 2
