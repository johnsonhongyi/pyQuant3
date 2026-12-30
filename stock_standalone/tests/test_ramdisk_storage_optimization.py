# -*- coding: utf-8 -*-
"""tests/test_ramdisk_storage_optimization.py — RAMDisk 极限存储优化、fusion_shadow 压缩与 24x7 水位守卫专项测试。"""
from __future__ import annotations

import json
import os
import time

import pytest


# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 (方案第38步): JSONL 去重瘦身 + 滚动 Zstd 压缩转储 + RAMDisk 历史清理
# ─────────────────────────────────────────────────────────────────────────────

def test_shadow_event_snapshot_dedup_and_hydrate_compat(tmp_path):
    from ats.fusion.shadow import _slim_event_snapshot
    from ats.fusion import shadow_io

    ev_dict = {
        "code": "002281",
        "ts": 1796867732.123456,
        "price": 120.123456789,
        "pct": 5.67891234,
        "extra": {
            "observation_evidence": {"anchors": {"ch_bc2": 45}, "early_signals": {"sig": [1, 2, 3]}},
            "vol_ratio_5d": 2.3456789,
            "nested_ts": 1796867700.987654,
        },
    }
    slim = _slim_event_snapshot(ev_dict)
    assert "observation_evidence" not in slim["extra"]
    assert "observation_evidence" in ev_dict["extra"]  # 不修改原 dict
    assert slim["ts"] == 1796867732.123456  # 时间戳保留完整精度
    assert slim["extra"]["nested_ts"] == 1796867700.987654
    assert slim["price"] == 120.1235
    assert slim["extra"]["vol_ratio_5d"] == 2.3457

    # 模拟明文分片写入与 DayLogCursor 压缩 + hydrate() 按需还原兼容
    row = {
        "schema": 2,
        "ts": 1796867732.123456,
        "code": "002281",
        "event_snapshot": slim,
        "observation_evidence": ev_dict["extra"]["observation_evidence"],
        "track": {"stage": "HOLD"},
    }
    shard = tmp_path / "2026-12-10_111.jsonl"
    raw_line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
    shard.write_text(raw_line + "\n", encoding="utf-8")

    cur = shadow_io.DayLogCursor(compact=True)
    assert cur.refresh([str(shard)])
    compact_row = cur.rows()[0]
    assert "observation_evidence" not in compact_row
    hydrated = shadow_io.hydrate(compact_row)
    assert hydrated["observation_evidence"]["anchors"]["ch_bc2"] == 45
    assert hydrated["event_snapshot"]["extra"]["observation_evidence"]["anchors"]["ch_bc2"] == 45


def test_shadow_writer_rolling_zstd_offload_and_daylog_cursor_seamless_read(tmp_path, monkeypatch):
    from ats.fusion import shadow_writer, shadow_io
    from ats.fusion.shadow_compression import HAS_ZSTD, detect_compression

    local_dir = tmp_path / "ssd" / "fusion_shadow"
    ram_dir = tmp_path / "ram" / "fusion_shadow"
    local_dir.mkdir(parents=True)
    ram_dir.mkdir(parents=True)
    monkeypatch.setattr(shadow_writer, "ram_directory", lambda _d: str(ram_dir))
    monkeypatch.setattr(shadow_io, "ram_directory", lambda _d: str(ram_dir))
    shadow_writer.set_ramdisk_bypass(False)

    day = "2026-12-10"
    writer = shadow_writer.ShadowWriter(str(local_dir), day, rotate_bytes=1200)
    try:
        assert writer.on_ramdisk is True
        # 写入超过 1200B x 2 的事件触发自动滚动压缩转储
        for idx in range(18):
            rec = {
                "schema": 2,
                "ts": 1796867000.0 + idx,
                "code": f"00228{idx % 5}",
                "source": "live_strategy",
                "event_snapshot": {"price": 100.0 + idx * 0.1, "extra": {"x": "pad_" * 20}},
            }
            writer.write(json.dumps(rec, ensure_ascii=False) + "\n")
    finally:
        writer.close(force=True)

    # 校验 SSD 上产生了压缩分片且 RAMDisk 旧热段已被清理，RAMDisk 占用显著受控
    ext = ".zst" if HAS_ZSTD else ".gz"
    archives = sorted(local_dir.glob(f"{day}_{os.getpid()}_s*.jsonl{ext}"))
    assert len(archives) >= 2
    for arch in archives:
        assert detect_compression(str(arch)) == ("zst" if HAS_ZSTD else "gz")

    ram_left = list(ram_dir.glob(f"{day}_*.jsonl"))
    ram_bytes = sum(p.stat().st_size for p in ram_left)
    assert ram_bytes < 1200

    # shadow_io.day_paths + DayLogCursor + read_paths 无缝还原全部 18 条记录
    dirs = shadow_io.log_directories(str(local_dir))
    paths = shadow_io.day_paths(dirs, day)
    rows, errors = shadow_io.read_paths(paths)
    assert not errors
    assert len(rows) == 18

    cur = shadow_io.DayLogCursor()
    assert cur.refresh(paths)
    assert len(cur.rows()) == 18
    assert not cur.errors


def test_cleanup_ramdisk_prior_days_verifies_ssd_archive_before_delete(tmp_path):
    from ats.fusion.shadow_archive import cleanup_ramdisk_prior_days
    from ats.fusion.shadow_compression import HAS_ZSTD, open_text_auto

    ram_dir = tmp_path / "ram"
    ssd_dir = tmp_path / "ssd"
    ram_dir.mkdir()
    ssd_dir.mkdir()

    old_file = ram_dir / "2026-12-08_999999.jsonl"
    cur_file = ram_dir / "2026-12-10_999999.jsonl"
    row_old = json.dumps({"ts": 1.0, "code": "002281", "day": "2026-12-08"}) + "\n"
    row_cur = json.dumps({"ts": 2.0, "code": "300394", "day": "2026-12-10"}) + "\n"
    old_file.write_text(row_old * 20, encoding="utf-8")
    cur_file.write_text(row_cur, encoding="utf-8")

    # 设定旧文件 mtime 已稳定
    old_mtime = time.time() - 3600
    os.utime(old_file, (old_mtime, old_mtime))

    res = cleanup_ramdisk_prior_days(str(ram_dir), str(ssd_dir), "2026-12-10", settle_seconds=60)
    assert not res["errors"]
    assert not old_file.exists()
    assert cur_file.exists()  # 当日文件受保护不被删
    ext = ".zst" if HAS_ZSTD else ".gz"
    ssd_arch = ssd_dir / f"2026-12-08_999999.jsonl{ext}"
    assert ssd_arch.is_file()
    with open_text_auto(str(ssd_arch), encoding="utf-8") as f:
        lines = f.read()
    assert lines == row_old * 20


def test_shadow_io_detects_corrupt_zst_without_breaking_siblings(tmp_path):
    from ats.fusion import shadow_io
    from ats.fusion.shadow_compression import write_bytes_compressed

    good = tmp_path / "2026-12-10_11.jsonl.zst"
    bad = tmp_path / "2026-12-10_22.jsonl.zst"
    write_bytes_compressed(
        str(good),
        (json.dumps({"ts": 100.0, "code": "002281", "source": "live"}) + "\n").encode("utf-8"),
        use_zstd=True,
    )
    bad.write_bytes(b"\x28\xb5\x2f\xfdcorrupt-zst-payload")

    rows, errors = shadow_io.read_paths([str(good), str(bad)])
    assert len(rows) == 1
    assert rows[0]["code"] == "002281"
    assert len(errors) == 1 and str(bad) in errors[0]

    cur = shadow_io.DayLogCursor()
    cur.refresh([str(good), str(bad)])
    assert len(cur.rows()) == 1
    assert len(cur.errors) == 1


# ─────────────────────────────────────────────────────────────────────────────
# Phase 2 (方案第39步): HotPool 热冷物理分离、冷历史 Zstd 共享复用与本地镜像
# ─────────────────────────────────────────────────────────────────────────────

def test_hot_pool_cold_hot_split_lossless_roundtrip_and_cold_reuse(tmp_path):
    import math
    from ats.fusion import hot_pool as hp
    from ats.fusion.shadow_compression import HAS_ZSTD, detect_compression

    hp._LOADED_HOT_POOL_CACHE.clear()
    day = "2026-12-10"
    state = hp.HotPoolState()
    state.current_trade_date = day
    state.last_valid_ts = 1796868000.0
    state.seats["002281"] = hp.StockSeatState(
        "002281", day, seat="CORE_LEADER", price=122.5,
        evidence={"freshness": "same_day", "structure_strength": {"score": 88.0}},
    )
    state.observation_history = {
        "002281": [
            {"trade_date": "2026-12-08", "last_ts": 100.0, "score": 80.0, "supported_buckets": [1, 2], "strength": {"score": 80.0, "val": float("nan")}},
            {"trade_date": "2026-12-09", "last_ts": 200.0, "score": 84.0, "supported_buckets": [1, 2, 3], "strength": {"score": 84.0}},
            {"trade_date": day, "last_ts": 300.0, "score": 88.0, "supported_buckets": [4], "strength": {"score": 88.0}},
        ],
        "300394": [
            {"trade_date": "2026-12-08", "last_ts": 150.0, "score": 76.0, "strength": {"score": 76.0}},
        ],
    }

    out_dir = tmp_path / "hp"
    assert hp.save_hot_pool_state(state, str(out_dir))
    manifest = json.loads((out_dir / f"hot_pool_{day}.json").read_text(encoding="utf-8"))
    assert "cold_history" in manifest
    cold_path = out_dir / manifest["cold_history"]
    assert cold_path.is_file()
    if HAS_ZSTD:
        assert detect_compression(str(cold_path)) == "zst"

    # 验证 checkpoint 中只包含当日 hot_obs，不含前两日冷记录
    import gzip
    with gzip.open(out_dir / manifest["checkpoint"], "rt", encoding="utf-8") as f:
        cp_raw = json.load(f)
    assert [r["trade_date"] for r in cp_raw["observation_history"]["002281"]] == [day]
    assert "300394" not in cp_raw["observation_history"]

    # 第二次仅当日报价变化再保存：cold_history mtime 不变（0 字节重写，直接复用！）
    cold_mtime_1 = cold_path.stat().st_mtime_ns
    state.last_valid_ts = 1796868060.0
    state.observation_history["002281"][-1]["score"] = 90.0
    assert hp.save_hot_pool_state(state, str(out_dir))
    assert cold_path.stat().st_mtime_ns == cold_mtime_1

    # 连续两次调用 load_hot_pool_state（覆盖缓存未命中与缓存命中双路径）均完整还原 3 日 + NaN
    for _ in range(2):
        restored = hp.load_hot_pool_state(day, str(out_dir))
        assert restored is not None
        assert len(restored.observation_history["002281"]) == 3
        assert restored.observation_history["002281"][-1]["score"] == 90.0
        assert math.isnan(restored.observation_history["002281"][0]["strength"]["val"])
        assert len(restored.observation_history["300394"]) == 1

    # load_hot_pool_ui_state 也完整保留 3 日（且非末行剥离 strength）
    ui_state = hp.load_hot_pool_ui_state(day, str(out_dir))
    assert len(ui_state.observation_history["002281"]) == 3
    assert "strength" not in ui_state.observation_history["002281"][0]
    assert "strength" in ui_state.observation_history["002281"][-1]
    assert "strength" in ui_state.observation_history["300394"][-1]


def test_hot_pool_mirror_to_local_copies_cold_history_once(tmp_path):
    from ats.fusion import hot_pool as hp

    day = "2026-12-10"
    ram_dir = tmp_path / "ram"
    local_dir = tmp_path / "local"
    ram_dir.mkdir()
    local_dir.mkdir()

    state = hp.HotPoolState()
    state.current_trade_date = day
    state.last_valid_ts = 1796868000.0
    state.observation_history = {
        "002281": [
            {"trade_date": "2026-12-09", "last_ts": 200.0, "score": 84.0},
            {"trade_date": day, "last_ts": 300.0, "score": 88.0},
        ]
    }
    assert hp.save_hot_pool_state(state, str(ram_dir))
    assert hp._mirror_hot_pool_to_local(str(ram_dir), str(local_dir), day)
    mf_local = json.loads((local_dir / f"hot_pool_{day}.json").read_text(encoding="utf-8"))
    cold_local = local_dir / mf_local["cold_history"]
    assert cold_local.is_file()
    cold_mtime_1 = cold_local.stat().st_mtime_ns

    # 当日更新后再镜像：冷历史未变，local cold_history mtime 保持不动
    state.last_valid_ts = 1796868060.0
    state.observation_history["002281"][-1]["score"] = 91.0
    assert hp.save_hot_pool_state(state, str(ram_dir))
    assert hp._mirror_hot_pool_to_local(str(ram_dir), str(local_dir), day)
    assert cold_local.stat().st_mtime_ns == cold_mtime_1
    assert hp.load_hot_pool_state(day, str(local_dir)).observation_history["002281"][-1]["score"] == 91.0


# ---------------------------------------------------------------------------
# Phase 3 (方案第40步): 全局 RAMDisk 水位守卫与 24x7 自动清理/转储/HDF5联动
# ---------------------------------------------------------------------------
from pathlib import Path

def test_governor_four_level_watermark_hysteresis_and_degrade_recovery(tmp_path):
    import ramdisk_governor as rg

    ram_root = tmp_path / "ram"
    app_root = tmp_path / "app"
    ram_root.mkdir()
    app_root.mkdir()

    MB = 1024 * 1024
    total = 4096 * MB
    state = {"used": int(0.45 * total), "free": int(0.55 * total)}
    alerts = []

    def fake_usage(_path):
        return (total, state["used"], state["free"])

    gov = rg.RamDiskStorageGovernor(
        str(ram_root),
        str(app_root),
        disk_usage_fn=fake_usage,
        notifier=lambda lvl, msg, usage: alerts.append((lvl, msg, usage)),
        sync_global_bypass=False,
    )

    # L0 NORMAL
    res = gov.step(today="2026-12-10", now=1000.0)
    assert res["level"] == rg.LEVEL_NORMAL
    assert gov.is_degraded() is False

    # 进入 L1 WARN (>=60%), 回落至 55% 仍维持 L1 (<52% 才解除)
    state["used"], state["free"] = int(0.62 * total), int(0.38 * total)
    assert gov.step(today="2026-12-10", now=1060.0)["level"] == rg.LEVEL_WARN
    state["used"], state["free"] = int(0.55 * total), int(0.45 * total)
    assert gov.step(today="2026-12-10", now=1120.0)["level"] == rg.LEVEL_WARN
    state["used"], state["free"] = int(0.50 * total), int(0.50 * total)
    assert gov.step(today="2026-12-10", now=1180.0)["level"] == rg.LEVEL_NORMAL

    # 进入 L2 HIGH (>=75%), 回落至 63% 仍维持 L2 (<60% 才解除)
    state["used"], state["free"] = int(0.76 * total), int(0.24 * total)
    assert gov.step(today="2026-12-10", now=1240.0)["level"] == rg.LEVEL_HIGH
    state["used"], state["free"] = int(0.63 * total), int(0.37 * total)
    assert gov.step(today="2026-12-10", now=1300.0)["level"] == rg.LEVEL_HIGH
    assert gov.is_degraded() is False

    # 进入 L3 CRITICAL (free < 300MB 即使百分比未超 85%)
    state["used"], state["free"] = total - 250 * MB, 250 * MB
    res_crit = gov.step(today="2026-12-10", now=1360.0)
    assert res_crit["level"] == rg.LEVEL_CRITICAL
    assert gov.is_degraded() is True
    assert len(alerts) >= 2  # HIGH + CRITICAL

    # 未同时满足 used<65% 且 free>=600MB 时维持 L3 降级
    state["used"], state["free"] = int(0.62 * total), 500 * MB
    assert gov.step(today="2026-12-10", now=1420.0)["level"] == rg.LEVEL_CRITICAL
    assert gov.is_degraded() is True

    # 满足 used<65% 且 free>=600MB 解除 L3 降级
    state["used"], state["free"] = int(0.62 * total), 650 * MB
    res_rec = gov.step(today="2026-12-10", now=1480.0)
    assert res_rec["level"] < rg.LEVEL_CRITICAL
    assert gov.is_degraded() is False

    # 完全恢复至 NORMAL
    state["used"], state["free"] = int(0.40 * total), int(0.60 * total)
    assert gov.step(today="2026-12-10", now=1540.0)["level"] == rg.LEVEL_NORMAL


def test_governor_cleans_orphan_hash_dirs_and_stale_mei_safely(tmp_path):
    import ramdisk_governor as rg

    ram_root = tmp_path / "ram"
    app_root = tmp_path / "app"
    ram_root.mkdir()
    app_root.mkdir()

    gov = rg.RamDiskStorageGovernor(str(ram_root), str(app_root), sync_global_bypass=False)
    active_dir = Path(gov._active_shadow_ram_dir())
    active_dir.mkdir(parents=True, exist_ok=True)

    # 当前活跃目录：今日文件保留 + 昨日旧文件转储清理
    today_file = active_dir / "2026-12-10_100.jsonl"
    today_file.write_text('{"x": 1}\n', encoding="utf-8")
    prior_file = active_dir / "2026-12-09_100.jsonl"
    prior_file.write_text('{"x": 2}\n' * 10, encoding="utf-8")

    # 孤儿 hash 目录（前日残留，应转储清理并删除空目录）
    orphan_dir = ram_root / "fusion_shadow" / "1111222233334444"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_file = orphan_dir / "2026-12-08_200.jsonl"
    orphan_file.write_text('{"x": 3}\n' * 5, encoding="utf-8")

    # 活跃中的外部今日 hash 目录（含今日新鲜文件，应保护不被误删）
    fresh_other = ram_root / "fusion_shadow" / "aaaabbbbccccdddd"
    fresh_other.mkdir(parents=True, exist_ok=True)
    fresh_other_file = fresh_other / "2026-12-10_300.jsonl"
    fresh_other_file.write_text('{"x": 4}\n', encoding="utf-8")

    # Temp 僵尸 _MEI 与新鲜 _MEI
    temp_dir = ram_root / "Temp"
    stale_mei = temp_dir / "_MEI99999"
    stale_mei.mkdir(parents=True, exist_ok=True)
    stale_tmp = stale_mei / "runtime.dll"
    stale_tmp.write_bytes(b"old" * 100)

    fresh_mei = temp_dir / "_MEI88888"
    fresh_mei.mkdir(parents=True, exist_ok=True)
    fresh_tmp = fresh_mei / "active.dll"
    fresh_tmp.write_bytes(b"new" * 100)

    now_ts = 2_000_000_000.0
    for p in (prior_file, orphan_file, orphan_dir, stale_tmp, stale_mei):
        os.utime(p, (now_ts - 3600.0, now_ts - 3600.0))
    for p in (today_file, fresh_other_file, fresh_other, fresh_tmp, fresh_mei):
        os.utime(p, (now_ts - 10.0, now_ts - 10.0))

    shadow_res = gov.cleanup_fusion_shadow_ramdisk("2026-12-10", now=now_ts, aggressive=True)
    temp_res = gov.cleanup_stale_temp(now=now_ts, min_age_sec=600.0)

    assert today_file.exists()
    assert not prior_file.exists()
    assert not orphan_dir.exists()
    assert fresh_other_file.exists()
    assert not stale_mei.exists()
    assert fresh_mei.exists()
    assert shadow_res["removed_orphan_dirs"] >= 1
    assert temp_res["removed_entries"] >= 1
    # 验证前日文件已压缩或归档到 SSD persist_dir
    persist_files = list(Path(gov._active_persist_dir()).iterdir())
    assert any("2026-12-09" in p.name for p in persist_files)
    assert any("2026-12-08" in p.name for p in persist_files)


def test_cleanup_stale_temp_skips_dir_in_use_by_sibling_process(tmp_path, monkeypatch):
    import ramdisk_governor as rg

    ram_root = tmp_path / "ram"
    app_root = tmp_path / "app"
    ram_root.mkdir()
    app_root.mkdir()
    gov = rg.RamDiskStorageGovernor(str(ram_root), str(app_root), sync_global_bypass=False)
    temp_dir = ram_root / "Temp"
    live = temp_dir / "ats_nuitka"
    live.mkdir(parents=True, exist_ok=True)
    dll = live / "python3.dll"
    dll.write_bytes(b"x" * 50)
    now_ts = 2_000_000_000.0
    for p in (dll, live):
        os.utime(p, (now_ts - 7200.0, now_ts - 7200.0))

    real = rg._dir_in_use
    monkeypatch.setattr(rg, "_dir_in_use", lambda p: True)
    res = gov.cleanup_stale_temp(now=now_ts, min_age_sec=600.0)
    assert live.exists() and dll.exists()
    assert res["removed_entries"] == 0

    monkeypatch.setattr(rg, "_dir_in_use", real)
    res = gov.cleanup_stale_temp(now=now_ts, min_age_sec=600.0)
    assert not live.exists()


def test_governor_hdf5_prune_ratio_tracks_watermark_and_no_bare_file(tmp_path):
    import inspect
    import ramdisk_governor as rg

    # 强制合规：禁止裸 __file__ 路径推导
    src = inspect.getsource(rg)
    assert "__file__" not in src

    ram_root = tmp_path / "ram"
    app_root = tmp_path / "app"
    ram_root.mkdir()
    app_root.mkdir()

    MB = 1024 * 1024
    total = 4096 * MB
    state = {"used": int(0.40 * total), "free": int(0.60 * total)}
    gov = rg.RamDiskStorageGovernor(
        str(ram_root),
        str(app_root),
        disk_usage_fn=lambda _p: (total, state["used"], state["free"]),
        sync_global_bypass=False,
    )

    gov.step(today="2026-12-10", now=1000.0)
    assert gov.get_hdf5_prune_ratio(True) == 1.80
    assert gov.get_hdf5_prune_ratio(False) == 1.10

    state["used"], state["free"] = int(0.64 * total), int(0.36 * total)
    gov.step(today="2026-12-10", now=1060.0)
    assert gov.get_hdf5_prune_ratio(True) == 1.40

    state["used"], state["free"] = int(0.78 * total), int(0.22 * total)
    gov.step(today="2026-12-10", now=1120.0)
    assert gov.get_hdf5_prune_ratio(True) == 1.15

    state["used"], state["free"] = int(0.90 * total), int(0.10 * total)
    gov.step(today="2026-12-10", now=1180.0)
    assert gov.get_hdf5_prune_ratio(True) == 1.02
    assert gov.get_hdf5_prune_ratio(False) == 1.0


def test_24x7_multiday_rolling_keeps_ramdisk_bounded(tmp_path):
    import ramdisk_governor as rg
    from ats.fusion import shadow_writer as sw

    ram_root = tmp_path / "ram"
    app_root = tmp_path / "app"
    ram_root.mkdir()
    app_root.mkdir()

    MB = 1024 * 1024
    total = 4096 * MB
    state = {"used": int(0.65 * total), "free": int(0.35 * total)}

    gov = rg.RamDiskStorageGovernor(
        str(ram_root),
        str(app_root),
        disk_usage_fn=lambda _p: (total, state["used"], state["free"]),
        sync_global_bypass=True,
    )
    active_shadow = Path(gov._active_shadow_ram_dir())
    active_shadow.mkdir(parents=True, exist_ok=True)

    now_ts = 2_000_000_000.0
    try:
        # 模拟 Day 1 (2026-12-08) 残留日志与热榜文件
        d1_shadow = active_shadow / "2026-12-08_1234.jsonl"
        d1_shadow.write_text('{"code": "002281"}\n' * 200, encoding="utf-8")
        d1_hp = ram_root / "hot_pool_2026-12-08.checkpoint.0.json.gz"
        d1_hp.write_bytes(b"hp-d1" * 100)
        os.utime(d1_shadow, (now_ts - 7200.0, now_ts - 7200.0))
        os.utime(d1_hp, (now_ts - 7200.0, now_ts - 7200.0))

        # Day 2 (2026-12-09) L1 巡检应将 Day 1 转储 SSD 并删除 RAMDisk 文件
        res_d2 = gov.step(today="2026-12-09", now=now_ts)
        assert res_d2["level"] == rg.LEVEL_WARN
        assert not d1_shadow.exists()
        assert not d1_hp.exists()
        assert (app_root / "logs" / "hot_pool" / "hot_pool_2026-12-08.checkpoint.0.json.gz").exists()

        # Day 3 (2026-12-10) 水位飙升至 L3，自动激活全局 bypass 并降级；随后回落解除
        state["used"], state["free"] = int(0.88 * total), int(0.12 * total)
        res_crit = gov.step(today="2026-12-10", now=now_ts + 3600.0)
        assert res_crit["degraded"] is True
        assert sw.is_ramdisk_bypassed() is True

        state["used"], state["free"] = int(0.45 * total), int(0.55 * total)
        res_norm = gov.step(today="2026-12-10", now=now_ts + 7200.0)
        assert res_norm["degraded"] is False
        assert sw.is_ramdisk_bypassed() is False
    finally:
        sw.set_ramdisk_bypass(False)


def test_unified_zstd_pickle_and_downstream_readers(tmp_path):
    """验证 load_pickle_auto / load_pickle_stream 与 P1/P2 全部下游读取端均支持 Zstd/Gzip/明文。"""
    import gzip
    import json
    import pickle
    from ats.fusion.shadow_compression import (
        HAS_ZSTD,
        load_pickle_auto,
        load_pickle_stream,
        write_bytes_compressed,
    )
    from ats.resonance_funnel import load_hot_pool_seats_from_dir
    from tools.accept_fusion_production import accept

    payload = {"__version__": 2, "data": {"002645": [1, 2, 3], "600519": [4, 5]}}
    raw_bytes = pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)

    p_raw = tmp_path / "c_raw.pkl"
    p_raw.write_bytes(raw_bytes)
    assert load_pickle_auto(p_raw) == payload
    with open(p_raw, "rb") as f:
        assert load_pickle_stream(f) == payload

    p_gz = tmp_path / "c_gz.pkl"
    p_gz.write_bytes(gzip.compress(raw_bytes))
    assert load_pickle_auto(p_gz) == payload

    if HAS_ZSTD:
        p_zst = tmp_path / "c_zst.pkl"
        write_bytes_compressed(str(p_zst), raw_bytes, use_zstd=True, level=1)
        assert load_pickle_auto(p_zst) == payload

    # P1: resonance_funnel 读取 .json.zst 热榜 UI 快照
    hp_dir = tmp_path / "hp"
    hp_dir.mkdir()
    ui_name = "hot_pool_2026-12-25.ui.0.json.zst" if HAS_ZSTD else "hot_pool_2026-12-25.ui.0.json.gz"
    ui_obj = {"seats": {"002645": {"seat": "CORE_LEADER", "name": "华宏科技", "watch_score": 88.0}}}
    write_bytes_compressed(str(hp_dir / ui_name), json.dumps(ui_obj, ensure_ascii=False).encode("utf-8"), use_zstd=HAS_ZSTD)
    (hp_dir / "hot_pool_2026-12-25.json").write_text(json.dumps({"ui": ui_name}), encoding="utf-8")
    seats = load_hot_pool_seats_from_dir(str(hp_dir))
    assert "002645" in seats and seats["002645"]["name"] == "华宏科技"

    # P1: tools/accept_fusion_production 读取 .jsonl.zst 分段流水
    sh_dir = tmp_path / "prod" / "logs" / "fusion_shadow"
    sh_dir.mkdir(parents=True)
    rec = {"code": "002645", "ts": 1798162200.0, "trade_date": "2026-12-25", "price": 12.5, "writer_pid": 123, "source": "live"}
    sh_name = "2026-12-25_123_s001.jsonl.zst" if HAS_ZSTD else "2026-12-25_123_s001.jsonl.gz"
    write_bytes_compressed(str(sh_dir / sh_name), (json.dumps(rec) + "\n").encode("utf-8"), use_zstd=HAS_ZSTD)
    report = accept(str(tmp_path / "prod"))
    assert report["read_errors"] == []
    assert report["shadow_files"][0]["counts"]["rows"] == 1

    # P2: fusion_ladder_dialog._merge_records 支持 Zstd 压缩的旧影子流水
    from ats.ui.fusion_ladder_dialog import _merge_records
    merged = _merge_records(str(sh_dir / sh_name), [{"code": "600519", "ts": 1798162260.0, "price": 1500.0}])
    assert {r["code"] for r in merged} == {"002645", "600519"}


def test_ramdisk_governor_cleans_all_three_v3_npz_types(tmp_path):
    """验证 cleanup_stale_v3_npz 统一清理三类前日 V3 底座 .npz 与过期 .npz.tmp，保留当日文件。"""
    import os
    from ramdisk_governor import RamDiskStorageGovernor

    now_ts = 1798595000.0
    stale_files = [
        tmp_path / "daily_pos_matrix_2026-12-29.npz",
        tmp_path / "exhaustion_matrix_2026-12-29.npz",
        tmp_path / "main_uptrend_matrix_2026-12-29.npz",
        tmp_path / "exhaustion_matrix_2026-12-30.npz.tmp",
    ]
    keep_files = [
        tmp_path / "daily_pos_matrix_2026-12-30.npz",
        tmp_path / "exhaustion_matrix_2026-12-30.npz",
        tmp_path / "main_uptrend_matrix_2026-12-30.npz",
    ]
    for p in stale_files:
        p.write_bytes(b"stale")
        os.utime(p, (now_ts - 3600, now_ts - 3600))
    for p in keep_files:
        p.write_bytes(b"keep")
        os.utime(p, (now_ts, now_ts))

    gov = RamDiskStorageGovernor(ramdisk_root=str(tmp_path))
    res = gov.cleanup_stale_v3_npz("2026-12-30", now=now_ts)
    assert res["removed_files"] == len(stale_files)
    for p in stale_files:
        assert not p.exists()
    for p in keep_files:
        assert p.exists()

