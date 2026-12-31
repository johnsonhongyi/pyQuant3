# -*- coding: utf-8 -*-
"""
tests/test_signal_convergence_hub.py
专项验证：
1. SignalConvergenceHub 状态机生命周期、五维评分、09:15~09:24 撤单期静默入池与 55 分竞价观望拦截；
2. 持续性/质量递进门禁（横盘/缩量/封死涨停拦截 vs 价升/放量/共振升级放行 + 单日 3 次封顶）；
3. 板块/群体退潮 MacroEbbAggregator 聚合摘要 + AlertNotifier 8 槽分通道配额隔离（12 板块退潮 + 3 个股并发 -> 个股 0 OVERFLOW）；
4. 跨进程同股同方向 dir:BUY/RISK 语义与 TK 噪音过滤；
5. 盘后导出报告原子写入（UTF-8 无 BOM）；
6. 作战总台 CommandCenterDialog 第 3 个 Tab「🧠 信号收敛池」渲染烟雾测试；
7. 真实生产历史数据（2026-12-24 / 2026-12-25 spool）离线回放对比校验（路径不存在时自动 skip）。
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from pathlib import Path

import pytest

from ats.signal_convergence_hub import (
    SignalCandidate,
    SignalConvergenceHub,
    StockMonitorState,
    evaluate_signal_quality,
    extract_metrics_from_text,
    load_daily_convergence_report,
    parse_candidate_from_spool_record,
)


def _ts_today(hh: int, mm: int, ss: int = 0) -> float:
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, ss, 0, 0, -1))


def test_preopen_silent_and_low_auction_watch_blocked():
    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()

    # 09:16:16 集合竞价撤单期：入池但不发声
    d1 = hub.evaluate_and_admit(
        SignalCandidate(
            code="603112",
            name="华翔股份",
            source="龙头突击",
            direction="BUY",
            signal_kind="DUAL_ACCEL",
            reason="👑双加速·⏱️ 竞价观望 | 竞价阶段常规博弈",
            raw_score=55.0,
            price=12.5,
            day_pct=8.6,
            ts=_ts_today(9, 16, 16),
        ),
        regime_snap={"regime_light": "YELLOW_SELECTIVE"},
        scorecard_map={},
    )
    assert not d1.admit
    assert d1.decision_code == "SUPPRESS_PREOPEN"
    assert d1.state == "CANDIDATE"

    # 09:35 盘中仍带“竞价观望”或低分：拦截在池内
    d2 = hub.evaluate_and_admit(
        SignalCandidate(
            code="603112",
            name="华翔股份",
            source="龙头突击",
            direction="BUY",
            signal_kind="DUAL_ACCEL",
            reason="👑双加速·⏱️ 竞价观望 | 竞价阶段常规博弈",
            raw_score=55.0,
            price=12.5,
            day_pct=8.6,
            ts=_ts_today(9, 35, 0),
        ),
        regime_snap={"regime_light": "GREEN_OFFENSE"},
        scorecard_map={},
    )
    assert not d2.admit
    assert d2.decision_code == "SUPPRESS_LOW_QUALITY"


def test_progression_gate_blocks_flat_and_allows_real_upgrade_with_cap():
    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()
    reg = {"regime_light": "GREEN_OFFENSE"}
    t0 = _ts_today(9, 40, 0)

    # 首报：多源共振 G3 + Open≈Low + 站稳 VWAP + 放量 -> 放行
    c0 = SignalCandidate(
        code="300258",
        name="精锻科技",
        source="潮汐捕手",
        direction="BUY",
        signal_kind="FIRST_CATCH",
        reason="第一时间挖掘【可操作窗口】，精锻科技晋级G3 共振确认，开盘即最低",
        raw_score=90.0,
        price=10.0,
        day_pct=3.5,
        vwap=9.85,
        vwap_bias_pct=1.5,
        vol_ratio=2.0,
        amount_yuan=2.0e8,
        is_open_low=True,
        gradient=3,
        resonance_sources=("潮汐", "热榜"),
        ts=t0,
    )
    d0 = hub.evaluate_and_admit(c0, regime_snap=reg, scorecard_map={})
    assert d0.admit
    assert d0.decision_code == "EMIT_FIRST"
    assert d0.state == "QUALIFIED"

    # 冷却到期(+1000s)但价格横盘、量能未增、无新源 -> 进入 SATURATED 静默拦截
    c_flat = SignalCandidate(
        code="300258",
        name="精锻科技",
        source="潮汐捕手",
        direction="BUY",
        signal_kind="FIRST_CATCH",
        reason="第一时间挖掘【可操作窗口】，精锻科技G3",
        raw_score=90.0,
        price=10.05,
        day_pct=3.9,
        vwap=9.90,
        vwap_bias_pct=1.5,
        vol_ratio=2.05,
        amount_yuan=2.2e8,
        is_open_low=True,
        gradient=3,
        resonance_sources=("潮汐", "热榜"),
        ts=t0 + 1000.0,
    )
    d_flat = hub.evaluate_and_admit(c_flat, regime_snap=reg, scorecard_map={})
    assert not d_flat.admit
    assert d_flat.decision_code == "SUPPRESS_NO_PROGRESSION"
    assert d_flat.state == "SATURATED"

    # 真实递进 1：创业板价格推进 +4.5% 且量比放大 + 梯度升至 G4 -> 放行第 2 次
    c_up1 = SignalCandidate(
        code="300258",
        name="精锻科技",
        source="龙头突击",
        direction="BUY",
        signal_kind="GRADIENT_UPGRADE",
        reason="多维共振升级【可操作窗口】，精锻科技升至G4 主升领涨",
        raw_score=94.0,
        price=10.45,
        day_pct=8.1,
        vwap=10.15,
        vwap_bias_pct=2.9,
        vol_ratio=2.8,
        amount_yuan=3.5e8,
        is_open_low=True,
        gradient=4,
        resonance_sources=("潮汐", "热榜", "突击"),
        ts=t0 + 1100.0,
    )
    d_up1 = hub.evaluate_and_admit(c_up1, regime_snap=reg, scorecard_map={})
    assert d_up1.admit
    assert d_up1.decision_code == "EMIT_PROGRESSION"
    assert "【" in d_up1.progression_tag

    # 真实递进 2：再推进 +4.2% -> 放行第 3 次（达日上限）
    c_up2 = SignalCandidate(
        code="300258",
        name="精锻科技",
        source="每日天梯",
        direction="BUY",
        signal_kind="GRADIENT_UPGRADE",
        reason="放量延续突破，精锻科技冲击新高",
        raw_score=95.0,
        price=10.90,
        day_pct=12.6,
        vwap=10.55,
        vwap_bias_pct=3.3,
        vol_ratio=3.6,
        amount_yuan=5.0e8,
        is_open_low=True,
        gradient=4,
        resonance_sources=("潮汐", "热榜", "突击", "天梯"),
        ts=t0 + 2100.0,
    )
    d_up2 = hub.evaluate_and_admit(c_up2, regime_snap=reg, scorecard_map={})
    assert d_up2.admit
    assert d_up2.decision_code == "EMIT_PROGRESSION"

    # 第 4 次即使再大涨 -> 被日上限 3 次截断
    c_up3 = SignalCandidate(
        code="300258",
        name="精锻科技",
        source="每日天梯",
        direction="BUY",
        signal_kind="GRADIENT_UPGRADE",
        reason="继续突破",
        raw_score=96.0,
        price=11.35,
        day_pct=17.0,
        vwap=10.95,
        vwap_bias_pct=3.5,
        vol_ratio=4.5,
        amount_yuan=6.5e8,
        is_open_low=True,
        gradient=4,
        resonance_sources=("潮汐", "热榜", "突击", "天梯"),
        ts=t0 + 3200.0,
    )
    d_up3 = hub.evaluate_and_admit(c_up3, regime_snap=reg, scorecard_map={})
    assert not d_up3.admit
    assert d_up3.decision_code == "SUPPRESS_CAP"


def test_sealed_limit_up_suppressed():
    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()
    d = hub.evaluate_and_admit(
        SignalCandidate(
            code="002645",
            name="华宏科技",
            source="live_strategy",
            direction="BUY",
            signal_kind="BREAKOUT_STAR",
            reason="价格突破 13.54 涨幅 9.99%",
            raw_score=90.0,
            price=13.54,
            day_pct=9.99,
            vwap=13.2,
            vwap_bias_pct=2.5,
            vol_ratio=3.5,
            is_sealed_limit=True,
            gradient=4,
            resonance_sources=("潮汐", "热榜"),
            ts=_ts_today(10, 50, 0),
        ),
        regime_snap={"regime_light": "GREEN_OFFENSE"},
        scorecard_map={},
    )
    assert not d.admit
    assert d.decision_code == "SUPPRESS_SEALED"
    assert d.state == "SATURATED"


def test_macro_ebb_aggregator_and_alert_notifier_bucket_isolation():
    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()
    t0 = _ts_today(10, 15, 0)

    # 12 个板块同窗退潮 -> 压缩成 1 条批量摘要
    evts = [
        {"kind": "SECTOR_EBB", "new_sector": f"板块{i}", "follow_strength": 25.0 + i, "vwap_bias": -1.2, "lead_code": f"6000{i:02d}"}
        for i in range(12)
    ]
    summary = hub.aggregate_macro_ebb(evts, now_ts=t0)
    assert summary is not None
    assert summary["kind"] == "MACRO_EBB_SUMMARY"
    assert "12个板块" in summary["reason"]

    # 180s 内再次触发 -> 全局节流返回 None
    assert hub.aggregate_macro_ebb(evts, now_ts=t0 + 60.0) is None

    # AlertNotifier 8 槽分通道配额隔离：12 条板块退潮 + 3 条个股买点并发 -> 退潮 <= 2 槽，3 条个股买点全部入队
    from ats.alert_notifier import AlertNotifier
    notifier = AlertNotifier()
    notifier._notify_queue.clear()
    notifier._is_busy = True  # 保持队列不消费，直接检验槽位隔离
    notifier._busy_start_mono = time.monotonic()

    orig_sched = AlertNotifier._schedule_queue_processing
    AlertNotifier._schedule_queue_processing = staticmethod(lambda *a, **k: None)
    try:
        for i in range(12):
            notifier._enqueue_notification_item({
                "code": f"6001{i:02d}",
                "name": f"主线退潮·概念{i}",
                "reason": f"主线退潮警报，概念{i}由强转弱",
                "score": 96.0,
                "source": "潮汐退潮预警",
                "ts": t0 + i,
                "alert_only": True,
            })
        macro_cnt = sum(1 for q in notifier._notify_queue if AlertNotifier._channel_bucket_for_item(q) == "MACRO_EBB")
        assert macro_cnt <= 2

        buy_ok = 0
        for i in range(3):
            ok = notifier._enqueue_notification_item({
                "code": f"3002{i:02d}",
                "name": f"真龙{i}",
                "reason": f"多维共振升级，真龙{i}升至G4 主升领涨",
                "score": 92.0,
                "source": "潮汐捕手",
                "ts": t0 + 20 + i,
                "alert_only": True,
            })
            if ok:
                buy_ok += 1
        assert buy_ok == 3
        buy_cnt = sum(1 for q in notifier._notify_queue if AlertNotifier._channel_bucket_for_item(q) == "STOCK_BUY")
        assert buy_cnt == 3
    finally:
        AlertNotifier._schedule_queue_processing = orig_sched
        notifier._notify_queue.clear()
        notifier._is_busy = False


def test_alert_notifier_low_auction_watch_blocked_from_p0():
    from ats.alert_notifier import AlertNotifier
    item = {
        "code": "603112",
        "name": "华翔股份",
        "reason": "👑双加速·⏱️ 竞价观望 | 【👑双加速(光脚+缺口)】竞价阶段常规博弈 (+8.6%)",
        "score": 55.0,
        "source": "龙头突击",
    }
    assert AlertNotifier._compute_priority_rank(item) > 1


def test_export_daily_convergence_report_utf8_no_bom(tmp_path):
    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()
    for idx in range(20):
        hub.evaluate_and_admit(
            SignalCandidate(
                code=f"0000{idx:02d}",
                name=f"测试股{idx}",
                source="潮汐捕手",
                direction="BUY",
                signal_kind="OPEN_LOW_VWAP_CONFIRMED",
                reason="光脚均线主升确认",
                raw_score=90.0,
                price=32.0 + idx,
                day_pct=3.5,
                vwap=31.5 + idx,
                vwap_bias_pct=1.6,
                vol_ratio=2.2,
                is_open_low=True,
                gradient=4,
                resonance_sources=("潮汐", "热榜"),
                ts=_ts_today(10, 0, idx % 59),
            ),
            regime_snap={"regime_light": "GREEN_OFFENSE"},
            scorecard_map={},
        )
    res = hub.export_daily_convergence_report(day="2026-12-25", root_dir=tmp_path)
    md_raw = Path(res["md_path"]).read_bytes()
    assert not md_raw.startswith(b"\xef\xbb\xbf")
    assert len(md_raw) > 20
    assert res["compressed_bytes"] < res["raw_bytes"]
    assert res["archive_path"].endswith((".zst", ".gz"))
    loaded = load_daily_convergence_report(res["archive_path"])
    assert loaded["schema_ver"] == 2
    assert loaded["summary"]["pool_size"] == 20
    assert len(loaded["rows"]) == 20
    assert loaded["rows"][0]["code"].startswith("0000")
    assert loaded["rows"][0]["vwap_bias_pct"] == pytest.approx(1.6, abs=0.05)


def test_legacy_spool_text_feature_extraction_and_compact_detail():
    # 旧版无 detail 字段：正则精准回填
    legacy_rec = {
        "code": "300258",
        "name": "精锻科技",
        "source": "龙头突击",
        "score": 100.0,
        "trigger_price": 10.2,
        "ts": _ts_today(10, 31, 6),
        "reason": "🚀缺口加速·⚡ 扫盘冲板 | 【突破多日平台】【🚀缺口加速】主力主动扫买冲击涨停 (买盘压强39%), 站稳均线(+2.9%), 极速抢跑点 | 多维:潮汐+热榜+突击(G3 共振确认)",
    }
    m = extract_metrics_from_text(legacy_rec["reason"])
    assert m["vwap_bias_pct"] == pytest.approx(2.9)
    assert m["gradient"] == 3
    assert m["resonance_sources"] == ("潮汐", "热榜", "突击")
    c_legacy = parse_candidate_from_spool_record(legacy_rec)
    assert c_legacy.vwap_bias_pct == pytest.approx(2.9)
    assert c_legacy.gradient == 3
    assert len(c_legacy.resonance_sources) == 3

    # 新版结构化短键 detail 优先于正文正则
    new_rec = {
        **legacy_rec,
        "detail": {"vb": 1.8, "vr": 2.6, "g": 4, "ol": 1, "a": 3.5, "sec": "机器人"},
    }
    c_new = parse_candidate_from_spool_record(new_rec)
    assert c_new.vwap_bias_pct == pytest.approx(1.8)
    assert c_new.vol_ratio == pytest.approx(2.6)
    assert c_new.gradient == 4
    assert c_new.is_open_low is True
    assert c_new.amount_yuan == pytest.approx(3.5e8)
    assert c_new.sector == "机器人"


def test_unified_ledger_spool_compact_and_zstd_archive_roundtrip(tmp_path):
    import sqlite3
    from ats.unified_signal_ledger import UnifiedSignalLedger

    spool_dir = tmp_path / "spool"
    db_path = tmp_path / "ul.db"
    ledger = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)

    today_s = time.strftime("%Y-%m-%d")
    old_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 2 * 86400))
    old_ts = time.time() - 2 * 86400

    # 写入昨日和今日的紧凑 spool（包含空值省略测试 + detail 短键）
    for i in range(10):
        ledger.append_alert_spool("ats", {
            "trade_date": old_day,
            "ts": old_ts + i,
            "source": "龙头突击",
            "code": f"30025{i}",
            "name": f"标的{i}",
            "priority_tier": "P1_ACTION",
            "priority_rank": 2,
            "score": 92.5,
            "trigger_price": 0.0,
            "trigger_pct": 0.0,
            "buyable_status": "",
            "market_regime": "",
            "title": "",
            "voice_text": "",
            "delivery_status": "DELIVERED",
            "reason": f"测试紧凑写入 {i}",
            "detail": {"vb": 1.5, "vr": 2.4, "g": 3, "ol": 1},
        })
    ledger.append_alert_spool("ats", {
        "trade_date": today_s,
        "ts": time.time(),
        "source": "龙头突击",
        "code": "600519",
        "name": "贵州茅台",
        "priority_tier": "P1_ACTION",
        "priority_rank": 2,
        "score": 90.0,
        "delivery_status": "DELIVERED",
        "reason": "今日热态保留明文",
    })

    old_plain = spool_dir / f"spool_alerts_ats_{old_day}.jsonl"
    today_plain = spool_dir / f"spool_alerts_ats_{today_s}.jsonl"
    first_row = json.loads(old_plain.read_text(encoding="utf-8").splitlines()[0])
    # 空值/零值辅助字段已省略，detail 短键完整保留
    assert "voice_text" not in first_row
    assert "buyable_status" not in first_row
    assert "trigger_price" not in first_row
    assert first_row["detail"] == {"vb": 1.5, "vr": 2.4, "g": 3, "ol": 1}

    # 入库后再归档历史明文
    ing = ledger.ingest_spools()
    assert ing["alerts_inserted"] == 11
    arch = ledger.compress_historical_spools(keep_raw_days=1, zstd_level=6)
    assert arch["compressed_files"] == 1
    assert arch["bytes_after"] < arch["bytes_before"]
    assert not old_plain.exists()
    assert today_plain.exists()  # 当日热文件绝不被压缩删除

    # 全新实例读取压缩后的 .jsonl.zst/.gz 无损入库
    db2 = tmp_path / "ul2.db"
    ledger2 = UnifiedSignalLedger(db_path=db2, spool_dir=spool_dir)
    ing2 = ledger2.ingest_spools()
    assert ing2["alerts_inserted"] == 11
    with sqlite3.connect(str(db2)) as conn:
        row = conn.execute("SELECT detail_json FROM alert_broadcasts WHERE trade_date=? LIMIT 1", (old_day,)).fetchone()
        assert row is not None
        assert json.loads(row[0]) == {"vb": 1.5, "vr": 2.4, "g": 3, "ol": 1}


def test_command_center_convergence_tab_smoke(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ats.ui.command_center_dialog import CommandCenterDialog

    app = QApplication.instance() or QApplication([])
    dlg = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=tmp_path / "cc_layout.json",
        auto_start_timer=False,
    )
    try:
        assert hasattr(dlg, "tbl_convergence")
        assert dlg.bottom_tabs.count() >= 3
        dlg._render_convergence({
            "summary": {
                "pool_size": 1,
                "daily_non_p0_emits": 1,
                "daily_soft_budget": 60,
                "budget_remaining": 59,
                "first_emits": 1,
                "progression_emits": 0,
                "risk_emits": 0,
                "macro_ebb_emits": 0,
                "saturated_count": 0,
                "suppressed_total": 2,
            },
            "rows": [{
                "code": "000026",
                "name": "飞亚达",
                "state": "QUALIFIED",
                "state_label": "已放行",
                "quality_score": 88.5,
                "sources": "潮汐+热榜",
                "day_pct": 3.5,
                "vwap_bias_pct": 1.6,
                "vol_ratio": 2.2,
                "buy_broadcasts": 1,
                "risk_broadcasts": 0,
                "last_reason": "质量88达标放行",
            }],
        })
        assert dlg.tbl_convergence.rowCount() == 1
        assert "000026" in dlg.tbl_convergence.item(0, 0).text()
    finally:
        dlg.close()


def test_replay_real_production_spools_1224_1225():
    spool_dir = Path(r"D:\JohnsonProgram\instockMonitorTK\logs\signal_tracking\spool")
    p_ats_24 = spool_dir / "spool_alerts_ats_2026-12-24.jsonl"
    p_ats_25 = spool_dir / "spool_alerts_ats_2026-12-25.jsonl"
    p_tk_25 = spool_dir / "spool_alerts_tk_2026-12-25.jsonl"
    if not (p_ats_24.is_file() and p_ats_25.is_file() and p_tk_25.is_file()):
        pytest.skip("Production spool files not available")

    # 1. 回放 12-25 ATS：板块退潮聚合 + 非持仓重复抑制 + 全天预算
    SignalConvergenceHub.reset_for_testing()
    hub25 = SignalConvergenceHub.get_instance()
    reg25 = {"regime_light": "YELLOW_SELECTIVE"}
    admitted_25 = Counter()
    macro_batch = []
    macro_emits = 0
    raw_delivered_25 = 0
    for line in p_ats_25.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("delivery_status") != "DELIVERED":
            continue
        raw_delivered_25 += 1
        src = str(r.get("source") or "")
        nm = str(r.get("name") or "")
        ts = float(r.get("ts") or 0.0)
        if src == "大盘整点播报":
            continue
        if nm.startswith(("主线退潮·", "群体退潮·")):
            sec = nm.split("·", 1)[1] if "·" in nm else nm
            macro_batch.append({"kind": "SECTOR_EBB", "new_sector": sec, "follow_strength": 25.0, "vwap_bias": -1.5, "lead_code": r.get("code")})
            if len(macro_batch) >= 3:
                if hub25.aggregate_macro_ebb(macro_batch, now_ts=ts) is not None:
                    macro_emits += 1
                macro_batch.clear()
            continue
        cand = parse_candidate_from_spool_record(r, owner_override="ats")
        dec = hub25.evaluate_and_admit(
            cand,
            regime_snap=reg25,
            scorecard_map={},
        )
        if dec.admit:
            admitted_25[src] += 1
    assert macro_emits <= 12
    assert sum(admitted_25.values()) <= 70
    assert raw_delivered_25 > 500

    # 2. 回放 12-24 ATS 精锻科技 (300258)：使用旧版文本正则回填后应成功召回并收敛至 1~3 次
    SignalConvergenceHub.reset_for_testing()
    hub24 = SignalConvergenceHub.get_instance()
    jd_raw, jd_admit = 0, 0
    for line in p_ats_24.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("delivery_status") != "DELIVERED" or str(r.get("code")) != "300258":
            continue
        jd_raw += 1
        dec = hub24.evaluate_and_admit(
            parse_candidate_from_spool_record(r, owner_override="ats"),
            regime_snap={"regime_light": "GREEN_OFFENSE"},
            scorecard_map={},
        )
        if dec.admit:
            jd_admit += 1
    assert jd_raw >= 20
    assert 1 <= jd_admit <= 3

    # 3. 回放 12-25 TK 飞亚达 (000026) 与华宏科技 (002645)：41/39 次压缩至 <= 3 次
    SignalConvergenceHub.reset_for_testing()
    hub_tk = SignalConvergenceHub.get_instance()
    tk_admit = Counter()
    tk_raw = Counter()
    for line in p_tk_25.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("delivery_status") != "DELIVERED":
            continue
        code = str(r.get("code") or "")
        if code not in ("000026", "002645"):
            continue
        tk_raw[code] += 1
        rsn = str(r.get("reason") or "")
        tier = str(r.get("priority_tier") or "P2_WATCH")
        # 模拟 TK 非持仓降噪
        if tier == "P2_WATCH" or any(kw in rsn for kw in ("走弱观察", "禁止追高", "[日线]", "[Risk] 持有", "持有 仓位", "[T+1限制]")):
            continue
        dec = hub_tk.evaluate_and_admit(
            SignalCandidate(
                code=code,
                name=str(r.get("name") or code),
                source="live_strategy",
                direction="RISK" if tier == "P0_PROTECT" else "BUY",
                signal_kind=tier,
                reason=rsn,
                raw_score=float(r.get("score") or 85.0),
                price=float(r.get("trigger_price") or 0.0),
                ts=float(r.get("ts") or 0.0),
                owner="tk",
            ),
            regime_snap={"regime_light": "YELLOW_SELECTIVE"},
            scorecard_map={},
        )
        if dec.admit:
            tk_admit[code] += 1
    assert tk_raw["000026"] >= 30 and tk_admit["000026"] <= 3
    assert tk_raw["002645"] >= 30 and tk_admit["002645"] <= 3


def test_alert_notifier_convergence_gate_and_pre_converged_no_double_count():
    SignalConvergenceHub.reset_for_testing()
    from ats.alert_notifier import AlertNotifier

    notifier = AlertNotifier()
    notifier._notify_queue.clear()
    notifier._observer_alert_state.clear()
    notifier._stock_alert_state.clear()
    notifier._enable_convergence_gate_in_test = True
    orig_sched = AlertNotifier._schedule_queue_processing
    AlertNotifier._schedule_queue_processing = staticmethod(lambda *a, **k: None)
    try:
        # 1. 直连未预收敛的低分竞价观望信号 -> 被兜底总闸口拦截（不进队列）
        ok_low = notifier.notify_special_signal(
            code="603112",
            name="华翔股份",
            reason="👑双加速·⏱️ 竞价观望 | 竞价阶段常规博弈",
            score=55.0,
            source="龙头突击",
            alert_only=True,
            silent=True,
        )
        assert ok_low is False
        assert len(notifier._notify_queue) == 0

        # 2. 上游已调用过 SignalConvergenceHub 的信号传 pre_converged=True -> 不会二次扣减预算
        hub = SignalConvergenceHub.get_instance()
        dec = hub.evaluate_and_admit(
            SignalCandidate(
                code="300750",
                name="宁德时代",
                source="龙头突击",
                direction="BUY",
                signal_kind="OPEN_LOW_VWAP_CONFIRMED",
                reason="光脚均线主升确认",
                raw_score=92.0,
                price=250.0,
                day_pct=3.5,
                vwap_bias_pct=1.5,
                vol_ratio=2.4,
                is_open_low=True,
                gradient=4,
                resonance_sources=("潮汐", "热榜"),
                ts=_ts_today(10, 5, 0),
            ),
            regime_snap={"regime_light": "GREEN_OFFENSE"},
            scorecard_map={},
        )
        assert dec.admit
        emits_before = hub.get_pool_snapshot()["summary"]["daily_non_p0_emits"]
        ok_pre = notifier.notify_special_signal(
            code="300750",
            name="宁德时代",
            reason="光脚均线主升确认",
            score=92.0,
            source="龙头突击",
            alert_only=True,
            silent=True,
            pre_converged=True,
        )
        assert ok_pre is True
        assert hub.get_pool_snapshot()["summary"]["daily_non_p0_emits"] == emits_before
    finally:
        notifier._enable_convergence_gate_in_test = False
        notifier._notify_queue.clear()
        AlertNotifier._schedule_queue_processing = orig_sched


def test_watched_favorite_stock_ebb_not_suppressed():
    SignalConvergenceHub.reset_for_testing()
    from ats.fusion.catcher_alignment import CatcherAlignmentEngine, CatcherMultiDayLedger
    from ats.fusion.catcher_broadcaster import CatcherBroadcaster

    ledger = CatcherMultiDayLedger(persist_enabled=False)
    eng = CatcherAlignmentEngine(ledger=ledger)
    captured = []

    class _FakeNotifier:
        _notify_queue = ()

        def notify_special_signal(self, **kwargs):
            captured.append(kwargs)
            return True

    bc = CatcherBroadcaster(
        notifier_provider=lambda: _FakeNotifier(),
        bypass_session_check=True,
        enable_convergence_hub=True,
    )
    now = _ts_today(10, 30, 0)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    sent = bc.process_updates(
        [],
        [],
        eng,
        ebb_events=[{
            "kind": "EBB_BREAK_WARN",
            "code": "002281",
            "name": "光迅科技",
            "day": day,
            "ts": now,
            "vwap_bias": -2.4,
            "day_pct": -3.1,
            "ebb_reason": "破均转弱",
            "is_watched": True,
        }],
        now=now,
    )
    assert len(sent) == 1
    assert captured[0].get("pre_converged") is True
    assert captured[0].get("telemetry", {}).get("vb") == pytest.approx(-2.4)


def test_unified_ledger_prune_old_zst_and_corrupt_zst_resilience(tmp_path):
    from ats.unified_signal_ledger import UnifiedSignalLedger

    spool_dir = tmp_path / "spool"
    db_path = tmp_path / "ul.db"
    ledger = UnifiedSignalLedger(db_path=db_path, spool_dir=spool_dir)

    old_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 10 * 86400))
    old_ts = time.time() - 10 * 86400
    ledger.append_alert_spool("ats", {
        "trade_date": old_day,
        "ts": old_ts,
        "source": "龙头突击",
        "code": "300258",
        "name": "精锻科技",
        "priority_tier": "P1_ACTION",
        "priority_rank": 2,
        "score": 91.0,
        "delivery_status": "DELIVERED",
        "reason": "10天前测试记录",
    })
    ing1 = ledger.ingest_spools()
    assert ing1["alerts_inserted"] == 1
    arch = ledger.compress_historical_spools(keep_raw_days=1, zstd_level=6)
    assert arch["compressed_files"] == 1
    zst_files = list(spool_dir.glob("spool_*.jsonl.zst")) + list(spool_dir.glob("spool_*.jsonl.gz"))
    assert len(zst_files) == 1

    # 模拟超过 7 天：_has_prunable_ingested_spools 返回 True，且 ingest_spools_throttled 能真正删掉它
    assert ledger._has_prunable_ingested_spools(time.time(), prune_older_days=7) is True
    res_p = ledger.ingest_spools_throttled(min_interval_sec=0.0, prune_older_days=7)
    assert res_p["pruned"] == 1
    assert not zst_files[0].exists()
    assert ledger._has_prunable_ingested_spools(time.time(), prune_older_days=7) is False

    # 写入一个损坏的 .jsonl.zst：ingest_spools 应安全跳过且不抛异常
    corrupt_fp = spool_dir / f"spool_alerts_ats_{old_day}.jsonl.zst"
    corrupt_fp.write_bytes(b"\x28\xb5\x2f\xfdCORRUPT_DATA_BYTES")
    res_c = ledger.ingest_spools()
    assert res_c["alerts_inserted"] == 0


def test_tk_candidate_text_extraction_blocks_sealed_limit_and_keeps_redlist():
    from ats.signal_convergence_hub import _is_sealed_limit_pct

    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()

    # 封死涨停：即使旧格式只传 reason 字符串，也能提取 day_pct=9.99 识别封板拦截
    msg_sealed = "价格突破 13.54 涨幅 9.99% 量能 5.3 换手 6.21 | 站稳均线(+2.1%)"
    m_sealed = extract_metrics_from_text(msg_sealed)
    assert _is_sealed_limit_pct("002645", m_sealed["day_pct"]) is True
    d_sealed = hub.evaluate_and_admit(
        SignalCandidate(
            code="002645",
            name="华宏科技",
            source="live_strategy",
            direction="BUY",
            signal_kind="BREAKOUT_STAR",
            reason=msg_sealed,
            raw_score=90.0,
            price=13.54,
            day_pct=m_sealed["day_pct"],
            vwap_bias_pct=m_sealed["vwap_bias_pct"],
            vol_ratio=m_sealed["vol_ratio"],
            is_sealed_limit=_is_sealed_limit_pct("002645", m_sealed["day_pct"]),
            ts=_ts_today(10, 50, 0),
            owner="tk",
        ),
        regime_snap={"regime_light": "GREEN_OFFENSE"},
        scorecard_map={},
    )
    assert not d_sealed.admit
    assert d_sealed.decision_code == "SUPPRESS_SEALED"

    # 红榜 open_is_low：补全量价特征后绿灯日放行
    msg_red = "注意高优先级，华宏科技 分时强结构(开盘即最低) 涨幅 4.2% 量比 2.3 偏离均线+1.8%"
    m_red = extract_metrics_from_text(msg_red)
    d_red = hub.evaluate_and_admit(
        SignalCandidate(
            code="002646",
            name="测试红榜",
            source="live_strategy",
            direction="BUY",
            signal_kind="open_is_low",
            reason=msg_red,
            raw_score=88.0,
            price=12.0,
            day_pct=m_red["day_pct"],
            vwap_bias_pct=m_red["vwap_bias_pct"],
            vol_ratio=m_red["vol_ratio"],
            is_open_low=True,
            gradient=3,
            ts=_ts_today(10, 51, 0),
            owner="tk",
        ),
        regime_snap={"regime_light": "GREEN_OFFENSE"},
        scorecard_map={},
    )
    assert d_red.admit


def test_2026_12_28_live_samples_yellow_selective_admit_and_noise_block():
    """回归：2026-12-28 实盘 13 类真实样本在默认 YELLOW_SELECTIVE 生态下的放行与拦截契约。"""
    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()
    reg_y = {"regime_light": "YELLOW_SELECTIVE"}
    reg_r = {"regime_light": "RED_DEFENSE"}
    t0 = _ts_today(9, 53, 0)

    admit_cases = [
        SignalCandidate(
            code="601298", name="青岛港", source="梯度热榜", direction="BUY",
            signal_kind="OPEN_LOW_VWAP_CONFIRMED",
            reason="【梯度热榜】青岛港 光脚均线主升确认：开盘即最低且连续确认分时均线主升",
            raw_score=106.2, route_id="hot_pool:OPEN_LOW_VWAP_CONFIRMED", ts=t0,
        ),
        SignalCandidate(
            code="601299", name="青岛港有量", source="梯度热榜", direction="BUY",
            signal_kind="OPEN_LOW_VWAP_CONFIRMED",
            reason="【梯度热榜】青岛港 光脚均线主升确认：开盘即最低且连续确认分时均线主升 | 现价11.65",
            raw_score=106.2, price=11.59, vwap_bias_pct=0.43, vol_ratio=1.34,
            amount_yuan=0.47e8, is_open_low=True, route_id="hot_pool:OPEN_LOW_VWAP_CONFIRMED", ts=t0,
        ),
        SignalCandidate(
            code="002833", name="弘亚数控", source="梯度热榜", direction="BUY",
            signal_kind="OPEN_LOW_VWAP_CONFIRMED",
            reason="【梯度热榜】弘亚数控 站上趋势观察：个股量价结构确认且开盘即最低均线主升",
            raw_score=95.2, is_open_low=True, route_id="hot_pool:OPEN_LOW_VWAP_CONFIRMED", ts=t0,
        ),
        SignalCandidate(
            code="603699", name="纽威股份", source="梯度热榜", direction="BUY",
            signal_kind="PROMOTED_TO_CORE_LEADER",
            reason="【梯度热榜】纽威股份 晋级核心领涨：赛马突破晋级领涨且开盘即最低均线主升",
            raw_score=119.0, is_open_low=True, route_id="hot_pool:PROMOTED_TO_CORE_LEADER", ts=t0,
        ),
        SignalCandidate(
            code="000088", name="盐田港", source="ATS", direction="BUY",
            signal_kind="ATS",
            reason="🏇 赛马突然冒头·🛡️ 阶段低点·逆势特异承接 | 量比2.68x点火站稳VWAP",
            raw_score=92.0, price=5.4, day_pct=5.2, vwap_bias_pct=2.5, vol_ratio=2.68, ts=t0,
        ),
        SignalCandidate(
            code="601918", name="新集能源", source="潮汐捕手", direction="BUY",
            signal_kind="V3_SHADOW_SHADOW_ENTRY",
            reason="潮汐影子确认 | 现价10.67 | 观察带10.62~10.70 | 失效<10.51",
            raw_score=88.0, price=10.65, day_pct=3.0, vwap_bias_pct=1.24, vol_ratio=1.38,
            route_id="V3_SHADOW_SHADOW_ENTRY", ts=t0,
        ),
        SignalCandidate(
            code="002281", name="光迅科技", source="潮汐钟摆V3", direction="BUY",
            signal_kind="V3_K2_CHARGE",
            reason="钟摆引领冲关，光迅科技(002281)，所属紧凑题材光模块强度85",
            raw_score=91.0, price=50.0, day_pct=4.0, vwap_bias_pct=1.5, gradient=0,
            route_id="潮汐钟摆V3:V3_K2_CHARGE", ts=t0,
        ),
        SignalCandidate(
            code="300394", name="天孚通信", source="潮汐捕手", direction="BUY",
            signal_kind="FIRST_CATCH",
            reason="第一时间挖掘【可操作窗口】，天孚通信晋级G3 共振确认，涨幅+4.2%",
            raw_score=87.0, price=100.0, day_pct=4.2, gradient=3,
            resonance_sources=("tide", "hot_pool"), route_id="潮汐捕手:FIRST_CATCH", ts=t0,
        ),
        SignalCandidate(
            code="688023", name="安恒信息", source="live_strategy", direction="BUY",
            signal_kind="AUCTION_SNIPER",
            reason="🎯 [竞价狙击] 安恒信息(688023) 分=90 | Open≈Low强结构",
            raw_score=89.9, price=61.69, is_open_low=True,
            route_id="live_strategy:AUCTION_SNIPER", owner="tk", ts=t0,
        ),
        SignalCandidate(
            code="002648", name="红榜开盘最低", source="live_strategy", direction="BUY",
            signal_kind="open_is_low",
            reason="开盘即最低主升确认",
            raw_score=82.0, price=15.0, day_pct=3.0, is_open_low=True,
            route_id="live_strategy:open_is_low", owner="tk", ts=t0,
        ),
    ]
    for idx, cand in enumerate(admit_cases):
        cand.ts = t0 + idx * 65.0
        dec = hub.evaluate_and_admit(cand, regime_snap=reg_y, scorecard_map={})
        assert dec.admit, f"Expected admit for {cand.name} ({cand.source}), got {dec.decision_code} q={dec.quality_score} {dec.breakdown}"

    # 噪音/风控边界继续严格拦截
    block_cases = [
        ("竞价观望55分", SignalCandidate(
            code="603112", name="华翔股份", source="龙头突击", direction="BUY",
            signal_kind="DUAL_ACCEL", reason="👑双加速·⏱️ 竞价观望 | 竞价阶段常规博弈",
            raw_score=55.0, price=12.5, day_pct=8.6, ts=t0,
        ), reg_y, "SUPPRESS_LOW_QUALITY"),
        ("日线缩量噪音", SignalCandidate(
            code="603236", name="移远通信", source="live_strategy", direction="BUY",
            signal_kind="ALERT", reason="[日线] 移远通信 (603236) 极度缩量(13%) 企稳",
            raw_score=50.0, price=45.0, owner="tk", ts=t0,
        ), reg_y, "SUPPRESS_NON_HOLDING_NOISE"),
        ("HotPool REARMED", SignalCandidate(
            code="002987", name="京北方", source="hot_pool", direction="BUY",
            signal_kind="REARMED", reason="重新入池观察", raw_score=75.0, ts=t0,
        ), reg_y, "HOLD_IN_POOL"),
        ("普通低分ALERT", SignalCandidate(
            code="002017", name="东信和平", source="live_strategy", direction="BUY",
            signal_kind="ALERT", reason="弱势反抽 11.18", raw_score=72.0, owner="tk", ts=t0,
        ), reg_y, "HOLD_IN_POOL"),
        ("封死涨停9.99%", SignalCandidate(
            code="002645", name="华宏科技", source="live_strategy", direction="BUY",
            signal_kind="BREAKOUT_STAR", reason="价格突破 14.89 涨幅 9.99% 量能 8.4 | 站稳均线",
            raw_score=90.0, price=14.89, day_pct=9.99, is_sealed_limit=True, owner="tk", ts=t0,
        ), reg_y, "SUPPRESS_SEALED"),
        ("水下诱多", SignalCandidate(
            code="002999", name="诱多样本", source="ATS", direction="BUY",
            signal_kind="ATS", reason="水下诱多 弱势拉升", raw_score=90.0, day_pct=-2.0, ts=t0,
        ), reg_y, "HOLD_IN_POOL"),
        ("RED_DEFENSE非防守追涨", SignalCandidate(
            code="002998", name="红灯追涨", source="龙头突击", direction="BUY",
            signal_kind="LEADER_ATTACK", reason="🔥主动扫买 | 突破主升", raw_score=92.0, day_pct=5.0,
            vwap_bias_pct=1.5, vol_ratio=2.2, ts=t0,
        ), reg_r, None),
    ]
    for label, cand, reg, expected_code in block_cases:
        dec = hub.evaluate_and_admit(cand, regime_snap=reg, scorecard_map={})
        assert not dec.admit, f"Expected block for {label}, got admit q={dec.quality_score}"
        if expected_code:
            assert dec.decision_code == expected_code, f"{label}: expected {expected_code}, got {dec.decision_code}"


def test_classify_signal_tier_matches_stop_loss_variants():
    from ats.unified_signal_ledger import classify_signal_tier

    for msg in (
        "极速止损 仓位0% [风控优先] 早盘冲高杀跌",
        "趋势止损 仓位0% [风控优先] 跌破中线支撑",
        "止损 仓位0% [风控优先] 硬止损触发: 亏损7.2%",
        "[Risk] 止损 当前价 55.22 建议仓位 0%",
        "[Risk] 清仓 当前价 4.55 建议仓位 0%",
        "强制清仓 仓位0% 主升浪破位",
    ):
        tier, rsn = classify_signal_tier("MOMENTUM", action="持仓", message=msg, is_holding=True)
        assert tier == "P0_PROTECT", f"Expected P0_PROTECT for {msg}, got {tier} ({rsn})"


def test_notify_trading_signal_accepts_source_kwarg():
    from ats.alert_notifier import AlertNotifier

    notifier = AlertNotifier.get_instance()
    captured = []
    orig = notifier.notify_special_signal
    notifier.notify_special_signal = lambda **kw: (captured.append(kw) or True)
    try:
        ok = notifier.notify_trading_signal(
            code="002281",
            name="光迅科技",
            action="STOP",
            price=48.5,
            reason="硬止损清仓 100股",
            source="跟单清仓预警",
        )
        assert ok is True
        assert len(captured) == 1
        assert captured[0]["source"] == "跟单清仓预警"
    finally:
        notifier.notify_special_signal = orig


def test_alert_manager_bypass_fingerprint_debounce():
    from alert_manager import AlertManager

    am = AlertManager()
    orig_do_send = am._do_send_alert
    orig_enabled = am.enabled
    orig_voice = am.voice_enabled
    sent_msgs = []
    am.enabled = True
    am.voice_enabled = True
    am.stop_event.clear()
    am.message_cooldowns.clear()
    am._do_send_alert = lambda msg, priority=2, key=None, cooldown=0, **kw: sent_msgs.append(msg)
    try:
        am.send_alert("注意买入，测试股 价格突破 10.00元", priority=1)
        am.send_alert("注意买入，测试股 价格突破 10.50元", priority=1)
        assert len(sent_msgs) == 1
        am.send_alert("注意买入，测试股 价格突破 10.50元", priority=1, bypass_fingerprint_debounce=True)
        assert len(sent_msgs) == 2
    finally:
        am._do_send_alert = orig_do_send
        am.enabled = orig_enabled
        am.voice_enabled = orig_voice


def test_20cm_chase_penalty_vol_monotonicity_hot_rank_and_monitored_weak_structure():
    """验证 20cm 追高按板块比例缩放、量比 1.09 不倒挂、G3+ 轮播放行、监控池弱势/结构首报去重。"""
    SignalConvergenceHub.reset_for_testing()
    hub = SignalConvergenceHub.get_instance()
    reg_y = {"regime_light": "YELLOW_SELECTIVE"}
    t0 = _ts_today(9, 55, 0)

    # 1. 创业板 20cm 科恒股份 +9.3% vb=5.0 vr=1.96 不被 10cm >7% 阈值误扣 -12 分
    d_20cm = hub.evaluate_and_admit(
        SignalCandidate(
            code="300340", name="科恒股份", source="ATS", direction="BUY",
            signal_kind="ATS", reason="🏇 赛马突然冒头·深V收红 | 量比1.96x点火",
            raw_score=92.0, price=32.1, day_pct=9.3, vwap_bias_pct=5.0, vol_ratio=1.96, ts=t0,
        ),
        regime_snap=reg_y, scorecard_map={},
    )
    assert d_20cm.admit, f"20cm stock should not be penalized as 10cm chase: {d_20cm}"

    # 2. vol_ratio=1.09 的 600403 大有能源（潮汐影子确认）不因量比单调性倒挂被拦截
    d_vr109 = hub.evaluate_and_admit(
        SignalCandidate(
            code="600403", name="大有能源", source="潮汐捕手", direction="BUY",
            signal_kind="V3_SHADOW_SHADOW_ENTRY",
            reason="潮汐影子确认 | 现价4.83 | 观察带4.81~4.83 | 失效<4.74",
            raw_score=88.0, price=4.82, day_pct=0.42, vwap_bias_pct=1.47, vol_ratio=1.09,
            route_id="V3_SHADOW_SHADOW_ENTRY", ts=t0 + 10,
        ),
        regime_snap=reg_y, scorecard_map={},
    )
    assert d_vr109.admit, f"vol_ratio=1.09 should admit: {d_vr109}"

    # 3. HOT_RANK_ROTATION：G3+ 未封板放行，G1 低梯度继续拦截
    d_rot_g3 = hub.evaluate_and_admit(
        SignalCandidate(
            code="002281", name="光迅科技", source="潮汐捕手", direction="BUY",
            signal_kind="HOT_RANK_ROTATION",
            reason="强度热榜持续播报，光迅科技(002281) G3 共振确认，涨幅+3.2%",
            raw_score=84.0, price=50.0, day_pct=3.2, gradient=3,
            route_id="HOT_RANK_ROTATION", ts=t0 + 20,
        ),
        regime_snap=reg_y, scorecard_map={},
    )
    assert d_rot_g3.admit, f"G3 HOT_RANK_ROTATION should admit: {d_rot_g3}"

    d_rot_g1 = hub.evaluate_and_admit(
        SignalCandidate(
            code="002282", name="低梯度轮播", source="潮汐捕手", direction="BUY",
            signal_kind="HOT_RANK_ROTATION",
            reason="强度热榜持续播报，低梯度轮播 G1 观察",
            raw_score=76.0, price=10.0, day_pct=1.0, gradient=1,
            route_id="HOT_RANK_ROTATION", ts=t0 + 25,
        ),
        regime_snap=reg_y, scorecard_map={},
    )
    assert not d_rot_g1.admit

    # 4. 监控池弱势首报放行，同股重复立刻拦截；非自选非持仓边缘股仍拦截
    d_weak1 = hub.evaluate_and_admit(
        SignalCandidate(
            code="603069", name="海汽集团", source="live_strategy", direction="RISK",
            signal_kind="MOMENTUM",
            reason="走弱观察/禁止追高：跌破今日VWAP 11.87，并跌破昨日VWAP 11.86",
            raw_score=82.0, price=11.6, day_pct=-2.2, is_favorite=True, owner="tk",
            risk_level=1, ts=t0 + 30,
        ),
        regime_snap=reg_y, scorecard_map={},
    )
    assert d_weak1.admit and d_weak1.decision_code == "EMIT_RISK"
    d_weak2 = hub.evaluate_and_admit(
        SignalCandidate(
            code="603069", name="海汽集团", source="live_strategy", direction="RISK",
            signal_kind="MOMENTUM",
            reason="走弱观察/禁止追高：跌破今日VWAP 11.87，并跌破昨日VWAP 11.86",
            raw_score=82.0, price=11.58, day_pct=-2.3, is_favorite=True, owner="tk",
            risk_level=1, ts=t0 + 60,
        ),
        regime_snap=reg_y, scorecard_map={},
    )
    assert not d_weak2.admit and d_weak2.decision_code == "SUPPRESS_NO_PROGRESSION"

    d_weak_nonfav = hub.evaluate_and_admit(
        SignalCandidate(
            code="603999", name="边缘股", source="live_strategy", direction="RISK",
            signal_kind="MOMENTUM",
            reason="走弱观察/禁止追高：跌破今日VWAP 10.00，并跌破昨日VWAP 10.10",
            raw_score=82.0, price=9.9, is_favorite=False, is_holding=False, owner="tk",
            risk_level=1, ts=t0 + 35,
        ),
        regime_snap=reg_y, scorecard_map={},
    )
    assert not d_weak_nonfav.admit and d_weak_nonfav.decision_code == "SUPPRESS_NON_HOLDING_NOISE"

    # 5. 监控池有效结构首报放行，纯静态噪音继续拦截
    for idx, (code, name, sk, rsn, dp, vr) in enumerate((
        ("603395", "红四方", "INTRADAY_STRONG_BREAKOUT", "【低开走高】价格突破 22.37 涨幅 3.33% 量能 3.1 | 站稳均线", 3.33, 3.1),
        ("688629", "华丰科技", "INTRADAY_STRONG_BREAKOUT", "状态变更: IDLE->SCOUT 低开走高反弹确认", 2.1, 1.5),
        ("002268", "电科网安", "INTRADAY_STRONG_BREAKOUT", "电科网安 金针探底 (下影7.9倍)", 0.5, 1.2),
    )):
        d_st = hub.evaluate_and_admit(
            SignalCandidate(
                code=code, name=name, source="live_strategy", direction="BUY",
                signal_kind=sk, reason=rsn, raw_score=82.0, price=20.0,
                day_pct=dp, vol_ratio=vr, is_favorite=True,
                route_id=f"live_strategy:{sk}", owner="tk", ts=t0 + 40 + idx,
            ),
            regime_snap=reg_y, scorecard_map={},
        )
        assert d_st.admit, f"Expected structure admit for {name}: {d_st}"

    for label, rsn in (
        ("极度缩量", "[日线] 移远通信 (603236) 极度缩量(13%) 企稳"),
        ("持有仓位", "持有 仓位100% 主升浪稳定性确认"),
        ("均线压制", "价格突破 48.38 涨幅 -0.14% 量能 0.0 | 均线压制"),
    ):
        d_n = hub.evaluate_and_admit(
            SignalCandidate(
                code="603236", name=label, source="live_strategy", direction="BUY",
                signal_kind="ALERT", reason=rsn, raw_score=82.0, price=48.0,
                owner="tk", ts=t0 + 90,
            ),
            regime_snap=reg_y, scorecard_map={},
        )
        assert not d_n.admit, f"Expected noise block for {label}: {d_n}"


def test_dynamic_threshold_adaptive_and_recent_emits_persistence(tmp_path):
    cfg_path = tmp_path / "signal_convergence_config.json"
    reg_red = {"regime_light": "RED_DEFENSE"}
    t0 = time.time()

    # 1. 默认 RED_DEFENSE 下普通非防守追涨被拦截
    hub = SignalConvergenceHub(config_path=cfg_path)
    chase_cand = SignalCandidate(
        code="000888", name="测试追涨", source="LEADER_ATTACK", direction="BUY",
        signal_kind="LEADER_ATTACK", reason="🔥主动扫买 | 突破主升",
        raw_score=92.0, price=15.0, day_pct=4.5, vwap=14.78, vwap_bias_pct=1.5,
        vol_ratio=2.2, owner="ats", ts=t0,
    )
    d_default = hub.evaluate_and_admit(chase_cand, regime_snap=reg_red, scorecard_map={})
    assert not d_default.admit
    assert d_default.quality_score == 60.0

    # 2. 热更新 threshold_red=58.0 & persist=True 后立即放行并记录 recent_emits
    hub.update_config({"threshold_red": 58.0}, persist=True)
    assert cfg_path.is_file()
    d_admit = hub.evaluate_and_admit(
        SignalCandidate(**{**chase_cand.__dict__, "ts": t0 + 10}),
        regime_snap=reg_red, scorecard_map={},
    )
    assert d_admit.admit and d_admit.decision_code == "EMIT_FIRST"
    snap = hub.get_pool_snapshot()
    assert snap["summary"]["total_emits"] == 1
    assert snap["summary"]["window_60s_count"] == 1
    assert snap["summary"]["window_600s_count"] == 1
    assert snap["config"]["threshold_red"] == 58.0
    assert len(snap["recent_emits"]) == 1
    assert snap["recent_emits"][0]["code"] == "000888"
    assert snap["recent_emits"][0]["kind_label"] == "首报"

    # 3. 新实例从磁盘自动恢复配置
    hub_reload = SignalConvergenceHub(config_path=cfg_path)
    assert hub_reload.get_config()["threshold_red"] == 58.0

    # 4. 自适应诊断：TOO_QUIET / TOO_NOISY + 安全护栏 + preview_pool_impact
    hub_adapt = SignalConvergenceHub(config_path=tmp_path / "adapt_cfg.json")
    hub_adapt._day = "2026-12-28"
    for i in range(4):
        c_code = f"60020{i}"
        st = StockMonitorState(
            code=c_code, name=f"候选{i}", state="CANDIDATE",
            first_seen_ts=t0, last_seen_ts=t0 + 20, latest_quality=62.0,
        )
        hub_adapt._pool[c_code] = st
    hub_adapt._daily_suppressed["SUPPRESS_REGIME"] = 4
    diag_q = hub_adapt.evaluate_adaptive_status(now_ts=t0 + 30, regime_snap=reg_red)
    assert diag_q["status"] == "TOO_QUIET"
    assert diag_q["suggested_updates"]["threshold_red"] == 62.0
    pv = hub_adapt.preview_pool_impact({"threshold_red": 60.0}, regime_snap=reg_red)
    assert pv["newly_unlocked"] == 4
    res_q = hub_adapt.maybe_auto_adapt(now_ts=t0 + 30, regime_snap=reg_red, force=True, persist=True)
    assert res_q is not None
    assert hub_adapt.get_config()["threshold_red"] == 62.0

    # 模拟 10 分钟内刷屏 -> TOO_NOISY
    for i in range(15):
        hub_adapt._emit_timestamps_non_p0.append(t0 + 40 + i)
    diag_n = hub_adapt.evaluate_adaptive_status(now_ts=t0 + 60, regime_snap=reg_red)
    assert diag_n["status"] == "TOO_NOISY"
    assert diag_n["suggested_updates"]["threshold_red"] == 65.0

    # 一键微调 nudge & 恢复默认 reset_config
    nudged = hub_adapt.nudge_active_regime(-3.0, regime_snap=reg_red, persist=True)
    assert nudged["threshold_red"] == 59.0
    reset_cfg = hub_adapt.reset_config(persist=True)
    assert reset_cfg["threshold_red"] == 65.0
    assert reset_cfg["red_chase_penalty"] == 8.0


def test_command_center_tab_c_live_tuning_emits_stream_and_adapt(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ats.ui.command_center_dialog import CommandCenterDialog

    app = QApplication.instance() or QApplication([])
    cfg_path = tmp_path / "cc_conv_cfg.json"
    hub = SignalConvergenceHub(config_path=cfg_path)
    t0 = _ts_today(13, 40, 0)
    reg_red = {"regime_light": "RED_DEFENSE"}

    # 构造 1 条播报 + 若干候选用于试算与自适应
    hub.evaluate_and_admit(
        SignalCandidate(
            code="300750", name="宁德时代", source="潮汐捕手", direction="BUY",
            signal_kind="EXHAUSTION_LAUNCH", reason="超跌反攻放量破3V",
            raw_score=90.0, price=250.0, day_pct=3.2, vwap=245.0, vwap_bias_pct=2.0,
            vol_ratio=2.4, gradient=3, owner="ats", ts=t0,
        ),
        regime_snap=reg_red, scorecard_map={},
    )
    for i in range(3):
        c_code = f"00030{i}"
        hub._pool[c_code] = StockMonitorState(
            code=c_code, name=f"观察{i}", state="CANDIDATE",
            first_seen_ts=t0, last_seen_ts=t0 + 10, latest_quality=61.0,
        )
    hub._daily_suppressed["SUPPRESS_REGIME"] = 3

    dlg = CommandCenterDialog(
        root_dir=tmp_path,
        layout_config_path=tmp_path / "cc_layout.json",
        convergence_hub=hub,
        auto_start_timer=False,
    )
    try:
        snap = hub.get_pool_snapshot(limit=50)
        dlg._render_convergence(snap)
        assert "播1/" in dlg.bottom_tabs.tabText(dlg._conv_tab_index)
        assert dlg.tbl_conv_emits.rowCount() == 1
        assert "300750" in dlg.lbl_conv_latest_emit.text()
        assert "宁德时代" in dlg.tbl_conv_emits.item(0, 3).text()

        # 编辑 SpinBox -> dirty 标志置位，定时刷新不得覆盖用户未保存输入
        dlg.spn_thr_red.setValue(59.0)
        assert dlg._conv_cfg_dirty is True
        assert "未应用" in dlg.lbl_conv_cfg_status.text()
        dlg._render_convergence(hub.get_pool_snapshot(limit=50))
        assert dlg.spn_thr_red.value() == 59.0

        # 点击应用并保存 -> 立即生效并写盘
        dlg._on_conv_apply_config()
        assert dlg._conv_cfg_dirty is False
        assert hub.get_config()["threshold_red"] == 59.0
        assert cfg_path.is_file()

        # 预设「宽松」与「恢复默认」
        dlg._on_conv_apply_preset("宽松")
        assert hub.get_config()["threshold_red"] == 58.0
        assert hub.get_config()["daily_soft_budget"] == 500
        dlg._on_conv_reset_config()
        assert hub.get_config()["threshold_red"] == 65.0
        assert hub.get_config()["daily_soft_budget"] == 300

        # 切换自适应开关并持久化
        dlg.chk_conv_auto_adapt.setChecked(True)
        assert hub.get_config()["auto_adapt_enabled"] is True

        # 一键松一档(-3) & 采纳建议（先恢复默认并构造偏冷清态）
        dlg._on_conv_reset_config()
        hub._emit_timestamps_non_p0.clear()
        dlg._render_convergence(hub.get_pool_snapshot(limit=50))
        dlg._on_conv_accept_adapt()
        assert hub.get_config()["threshold_yellow"] <= 58.0
        prev_y = hub.get_config()["threshold_yellow"]
        dlg._on_conv_nudge(-3.0)
        assert hub.get_config()["threshold_yellow"] == prev_y - 3.0
    finally:
        dlg.close()


def test_reserved_priority_lane_and_budget_exhausted_diagnostics():
    """日预算耗尽时：普通信号拦为 SUPPRESS_BUDGET，高分首报与核心策略走独立保底通道，自适应诊断报 🔴日预算耗尽。"""
    hub = SignalConvergenceHub(
        config_override={
            "daily_soft_budget": 10,
            "reserved_high_score_min": 75.0,
            "reserved_daily_cap": 2,
            "window_60s_max": 20,
            "window_600s_max": 50,
            "threshold_yellow": 52.0,
            "adapt_target_per_10m_min": 2,
        }
    )
    reg = {"regime_light": "YELLOW_SELECTIVE"}
    base_ts = _ts_today(14, 15, 0)

    # 人工置满普通日预算 (10/10)，且过去10分钟窗口为空，模拟“上午吃光预算、午后静默”
    hub._day = time.strftime("%Y-%m-%d", time.localtime(base_ts))
    hub._daily_non_p0_emits = 10

    # 1. 普通非核心、质量分 < 75 的信号 → 必须被普通日预算拦截
    c_normal = SignalCandidate(
        code="000100",
        name="TCL科技",
        source="ATS",
        direction="BUY",
        signal_kind="INTRADAY_STRONG_BREAKOUT",
        reason="突破均线观察",
        raw_score=78.0,
        price=5.0,
        day_pct=2.1,
        vwap=4.95,
        vwap_bias_pct=1.0,
        vol_ratio=1.3,
        ts=base_ts,
    )
    d_normal = hub.evaluate_and_admit(c_normal, regime_snap=reg, scorecard_map={})
    assert d_normal.admit is False
    assert d_normal.decision_code == "SUPPRESS_BUDGET"
    assert d_normal.quality_score < 75.0

    # 2. 自适应诊断必须报 BUDGET_EXHAUSTED，绝不误报“节拍健康”或建议降门槛
    diag = hub.evaluate_adaptive_status(now_ts=base_ts + 1.0, regime_snap=reg)
    assert diag["status"] == "BUDGET_EXHAUSTED"
    assert "日预算耗尽 10/10" in diag["label"]
    assert diag["budget_exhausted"] is True
    assert diag["suppressed_budget_count"] >= 1
    assert diag["suggested_updates"] == {}

    # 3. 高分首次突破 (quality >= 75) → 走独立保底通道放行
    c_high = SignalCandidate(
        code="300750",
        name="宁德时代",
        source="ATS",
        direction="BUY",
        signal_kind="OPEN_LOW_VWAP_CONFIRMED",
        reason="开盘即最低站稳均线(1.2%) 量比2.3 多维:潮汐+热榜+突破",
        raw_score=94.0,
        price=260.0,
        day_pct=4.5,
        vwap=257.0,
        vwap_bias_pct=1.2,
        vol_ratio=2.3,
        is_open_low=True,
        gradient=3,
        resonance_sources=("潮汐捕手", "梯度热榜"),
        ts=base_ts + 2.0,
    )
    d_high = hub.evaluate_and_admit(c_high, regime_snap=reg, scorecard_map={})
    assert d_high.admit is True
    assert d_high.decision_code == "EMIT_FIRST"
    assert d_high.progression_tag == "【保底首报】"
    assert d_high.quality_score >= 75.0

    # 4. 核心策略（龙头突击）高分首次突破 → 同样走保底通道放行（第 2/2 条）
    c_core = SignalCandidate(
        code="600519",
        name="贵州茅台",
        source="龙头突击",
        direction="BUY",
        signal_kind="LEADER_ATTACK",
        reason="核心主升放量突破站稳均线(1.0%) 量比2.0",
        raw_score=90.0,
        price=1520.0,
        day_pct=3.8,
        vwap=1505.0,
        vwap_bias_pct=1.0,
        vol_ratio=2.0,
        gradient=2,
        ts=base_ts + 3.0,
    )
    d_core = hub.evaluate_and_admit(c_core, regime_snap=reg, scorecard_map={})
    assert d_core.admit is True
    assert d_core.decision_code == "EMIT_FIRST"
    assert d_core.progression_tag == "【保底首报】"

    # 5. 保底通道达到 reserved_daily_cap=2 后，第 3 条高分首报被拦为 SUPPRESS_BUDGET
    c_third = SignalCandidate(
        code="000858",
        name="五粮液",
        source="龙头突击",
        direction="BUY",
        signal_kind="LEADER_ATTACK",
        reason="核心主升放量突破站稳均线(1.1%) 量比2.4",
        raw_score=90.0,
        price=140.0,
        day_pct=4.1,
        vwap=138.5,
        vwap_bias_pct=1.1,
        vol_ratio=2.4,
        is_open_low=False,
        gradient=2,
        ts=base_ts + 4.0,
    )
    d_third = hub.evaluate_and_admit(c_third, regime_snap=reg, scorecard_map={})
    assert d_third.admit is False
    assert d_third.decision_code == "SUPPRESS_BUDGET"

    snap = hub.get_pool_snapshot(limit=20)
    assert snap["summary"]["reserved_emits"] == 2
    assert snap["summary"]["reserved_daily_cap"] == 2
    assert snap["summary"]["total_emits"] == 12

    # 6. 预算未满但被滑动窗限流 (SUPPRESS_BUDGET >= 3 且 10m<target_min) → 报 BUDGET_THROTTLED
    hub2 = SignalConvergenceHub(
        config_override={
            "daily_soft_budget": 100,
            "adapt_target_per_10m_min": 2,
        }
    )
    hub2._day = time.strftime("%Y-%m-%d", time.localtime(base_ts))
    hub2._daily_non_p0_emits = 20
    hub2._daily_suppressed["SUPPRESS_BUDGET"] = 5
    diag2 = hub2.evaluate_adaptive_status(now_ts=base_ts, regime_snap=reg)
    assert diag2["status"] == "BUDGET_THROTTLED"
    assert "节拍预算限流" in diag2["label"]
    assert diag2["suggested_updates"] == {}




