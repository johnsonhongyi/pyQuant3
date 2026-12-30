# -*- coding: utf-8 -*-
import datetime
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import power_mode_client as pmc


def test_fresh_manager_state_low_and_normal():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "power_plan_runtime_state.json"
        now_ts = 2000000000.0
        p.write_text(json.dumps({
            "host": "PC-1",
            "mode": "low",
            "rule_name": "午休节能",
            "updated_at": now_ts - 10.0,
        }), encoding="utf-8")
        info = pmc.get_power_mode_info(candidates=[p], now_ts=now_ts, host="PC-1")
        assert info["mode"] == "low"
        assert info["is_low_power"] is True
        assert info["source"] == "manager_state"
        assert info["rule_name"] == "午休节能"

        p.write_text(json.dumps({
            "host": "PC-1",
            "mode": "normal",
            "rule_name": "交易日高性能",
            "updated_at": now_ts - 5.0,
        }), encoding="utf-8")
        pmc.invalidate_cache()
        info2 = pmc.get_power_mode_info(candidates=[p], now_ts=now_ts, host="PC-1")
        assert info2["mode"] == "normal"
        assert info2["is_low_power"] is False
        assert info2["source"] == "manager_state"


def test_stale_or_wrong_host_falls_back_to_schedule_and_idle():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "power_plan_runtime_state.json"
        now_ts = 2000000000.0
        # 过期 > 600s
        p.write_text(json.dumps({
            "host": "PC-1",
            "mode": "low",
            "updated_at": now_ts - 900.0,
        }), encoding="utf-8")
        lunch_dt = datetime.datetime(2026, 12, 30, 12, 0)
        info_idle = pmc.get_power_mode_info(
            candidates=[p], now_ts=now_ts, now_dt=lunch_dt, host="PC-1", idle_fn=lambda: 120.0
        )
        assert info_idle["source"] == "fallback_schedule_idle"
        assert info_idle["is_low_power"] is True

        info_active = pmc.get_power_mode_info(
            candidates=[p], now_ts=now_ts, now_dt=lunch_dt, host="PC-1", idle_fn=lambda: 5.0
        )
        assert info_active["is_low_power"] is False

        # 主机名不匹配也回退
        p.write_text(json.dumps({
            "host": "OTHER-PC",
            "mode": "low",
            "updated_at": now_ts - 5.0,
        }), encoding="utf-8")
        pmc.invalidate_cache()
        trade_dt = datetime.datetime(2026, 12, 30, 10, 0)
        info_other = pmc.get_power_mode_info(
            candidates=[p], now_ts=now_ts, now_dt=trade_dt, host="PC-1", idle_fn=lambda: 999.0
        )
        assert info_other["source"] == "fallback_schedule_idle"
        assert info_other["is_low_power"] is False
