# -*- coding: utf-8 -*-
"""自适应保留策略、global.ini 自动分类原子保存与潮汐多日回放修复测试。"""
from __future__ import annotations

import configparser
import datetime
import types

import numpy as np

from JohnsonUtil import commonTips as cct
from ats.fusion.market_tide import MINUTES, TideDay
from ats.ui import market_tide_multiday as multiday
from realtime_data_service import DataPublisher


def test_compute_retention_policy_adapts_to_config_and_ramdisk(monkeypatch):
    cfg_small = types.SimpleNamespace(
        compute_lastdays=9,
        duration_sleep_time=180,
        kline_cache_max_len=850,
        sina_MultiIndex_limit=320,
        mem_threshold_mb=2800,
    )
    # 模拟 2.5 GB RAMDisk：320 MB 应完全放行，warnings 为空
    monkeypatch.setattr(
        cct.shutil,
        "disk_usage",
        lambda _p: types.SimpleNamespace(total=int(2.5 * 1024**3)),
    )
    monkeypatch.setattr(cct.os.path, "exists", lambda _p: True)
    p1 = cct.compute_retention_policy(cfg_small, ramdisk_dir="G:\\", now_date="2026-12-26")
    assert p1["target_trade_days"] == 10
    assert p1["bars_per_day"] == 85
    assert p1["recommended_kline_max_len"] == 850
    assert p1["effective_sina_limit_mb"] == 320
    assert p1["node_threshold"] >= 6_000_000
    assert p1["prune_idle_days"] >= 14
    assert p1["warnings"] == []

    # 调整 compute_lastdays 与 duration_sleep_time：策略必须随之动态联动
    cfg_longer = types.SimpleNamespace(
        compute_lastdays=15,
        duration_sleep_time=120,
        kline_cache_max_len=650,
        sina_MultiIndex_limit=500,
        mem_threshold_mb=2800,
    )
    # 模拟 1.2 GB 小 RAMDisk：护栏应自动收敛至 ~307 MB 并产出 warning
    monkeypatch.setattr(
        cct.shutil,
        "disk_usage",
        lambda _p: types.SimpleNamespace(total=int(1.2 * 1024**3)),
    )
    p2 = cct.compute_retention_policy(cfg_longer, ramdisk_dir="G:\\", now_date="2026-12-26")
    assert p2["target_trade_days"] == 16
    assert p2["bars_per_day"] == 125
    assert p2["recommended_kline_max_len"] == 2000
    assert p2["prune_idle_days"] > p1["prune_idle_days"]
    assert p2["effective_sina_limit_mb"] < 500
    assert len(p2["warnings"]) >= 2


def test_global_config_save_auto_categorizes_and_preserves_unknown_keys(tmp_path):
    ini_path = tmp_path / "global.ini"
    ini_path.write_text(
        "[general]\n"
        "custom_extra_key = keep_me\n"
        "kline_cache_max_len = 850\n"
        "compute_lastdays = 9\n"
        "ipc_node_id = node-123\n"
        "[custom_section]\n"
        "foo = bar\n",
        encoding="utf-8",
    )
    cfg = cct.GlobalConfig(str(ini_path))
    cfg.save()

    raw = ini_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    assert "# --- 2. 数据保留、缓存容量与内存保护" in text
    assert "# --- 6. 跨进程联动、IPC 与外部工具路径" in text
    assert "# --- 8. 其他与扩展自定义参数" in text

    parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    parser.read(str(ini_path), encoding="utf-8")
    assert parser.get("general", "custom_extra_key") == "keep_me"
    assert parser.get("general", "ipc_node_id") == "node-123"
    assert parser.get("general", "kline_cache_max_len") == "850"
    assert parser.get("custom_section", "foo") == "bar"

    # 空配置安全护栏：拒绝覆盖已有文件
    empty_cfg = object.__new__(cct.GlobalConfig)
    empty_cfg.cfg_file = str(ini_path)
    empty_cfg.cfg = configparser.ConfigParser(interpolation=None)
    empty_cfg.save()
    assert ini_path.stat().st_size > 0


def test_set_auto_switch_preserves_adaptive_thresholds_and_daily_reset_uses_policy(monkeypatch):
    pub = object.__new__(DataPublisher)
    pub.auto_switch_enabled = False
    pub.mem_threshold_mb = 2800
    pub.node_threshold = 6_375_000
    pub.update_count = 5
    pub.total_rows_processed = 100
    from collections import deque

    pub.batch_rates_dq = deque([1.0])
    pub._last_applied_batch_id = "x"
    pub._time_source_logged = True
    pub.verbose = False

    captured = {}

    class _DummyCache:
        def prune_stale_stocks(self, max_idle_days=3):
            captured["max_idle_days"] = max_idle_days

    pub.kline_cache = _DummyCache()

    pub.set_auto_switch(True)
    assert pub.auto_switch_enabled is True
    assert pub.mem_threshold_mb == 2800
    assert pub.node_threshold == 6_375_000

    monkeypatch.setattr(
        cct,
        "compute_retention_policy",
        lambda _cfg=None: {
            "prune_idle_days": 21,
            "compute_lastdays": 9,
            "kline_cache_max_len": 850,
        },
    )
    pub.daily_reset()
    assert captured["max_idle_days"] == 21


def test_tide_import_cache_seals_1500_close_slot_241():
    day = "2026-12-25"
    members = {f"0000{i:02d}": (f"股{i}", "银行") for i in range(1, 11)}
    td = TideDay(day, members, "2026-12-24")
    base_ts = int(datetime.datetime(2026, 12, 25, 0, 0, 0).timestamp())
    dtype = np.dtype(
        [
            ("time", "<i8"),
            ("open", "<f4"),
            ("high", "<f4"),
            ("low", "<f4"),
            ("close", "<f4"),
            ("volume", "<f4"),
            ("cum_vol_start", "<f4"),
        ]
    )
    bars = np.array(
        [
            (base_ts + 14 * 3600 + 55 * 60, 10.0, 10.1, 9.9, 10.0, 100.0, 0.0),
            (base_ts + 14 * 3600 + 58 * 60, 10.0, 10.2, 10.0, 10.1, 120.0, 100.0),
            (base_ts + 15 * 3600, 10.1, 10.2, 10.1, 10.2, 150.0, 220.0),
        ],
        dtype=dtype,
    )
    cache = {code: bars for code in members}
    td.import_cache(cache)
    assert td.latest == len(MINUTES) - 1 == 241


def test_tide_vwap_bias_works_without_prev_close_and_low_coverage_flagged(monkeypatch):
    day = "2026-12-21"
    members = {f"6000{i:02d}": (f"股{i}", "科技") for i in range(1, 11)}
    td = TideDay(day, members, "2026-12-18")
    # 不设置 prev_close，模拟首日无前日 K 线缓存场景
    assert np.all(~np.isfinite(td.prev_close))
    idxs = np.arange(len(members))
    td.insert(
        idxs,
        np.full(len(members), 9 * 3600 + 30 * 60),
        np.full(len(members), 10.0),
        volumes=np.full(len(members), 500.0),
        amounts=np.full(len(members), 5000.0),
    )
    td.insert(
        idxs,
        np.full(len(members), 9 * 3600 + 35 * 60),
        np.full(len(members), 10.5),
        volumes=np.full(len(members), 1000.0),
        amounts=np.full(len(members), 10000.0),
    )
    td.calculate()
    assert np.isfinite(td.vwap_bias[td.latest, 0])
    assert np.isfinite(td.above_vwap_ratio[td.latest, 0])
    assert np.all(~np.isfinite(td.day_pct[td.latest]))

    # load_days 低覆盖率标记验证
    big_members = {f"600{i:03d}": (f"股{i}", "科技") for i in range(1, 101)}
    small_cache = {}
    base_ts = int(datetime.datetime(2026, 12, 11, 0, 0, 0).timestamp())
    dtype = np.dtype(
        [
            ("time", "<i8"),
            ("open", "<f4"),
            ("high", "<f4"),
            ("low", "<f4"),
            ("close", "<f4"),
            ("volume", "<f4"),
            ("cum_vol_start", "<f4"),
        ]
    )
    sample_bars = np.array(
        [
            (base_ts + 9 * 3600 + 35 * 60, 10.0, 10.1, 9.9, 10.0, 100.0, 0.0),
            (base_ts + 9 * 3600 + 38 * 60, 10.0, 10.2, 10.0, 10.1, 120.0, 100.0),
        ],
        dtype=dtype,
    )
    # 仅 5/100 只股有数据，低于 15% 覆盖门槛
    for i in range(1, 6):
        small_cache[f"600{i:03d}"] = sample_bars

    monkeypatch.setattr(
        multiday,
        "read_roster_and_anchors",
        lambda _root, _day: (big_members, "2026-12-10", {}),
    )
    rows = multiday.load_days(("2026-12-11",), small_cache, ".", include_industry=False)
    assert len(rows) == 1
    assert rows[0]["low_coverage"] is True
    assert rows[0]["min_coverage"] == 30
