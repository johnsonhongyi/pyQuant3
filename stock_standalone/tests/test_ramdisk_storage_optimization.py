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
