# -*- coding: utf-8 -*-
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import power_mode_bridge as pmb


def dt(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi)


def test_legacy_config_compatibility():
    cfg = {
        "enabled": True,
        "high_perf_start": "08:00",
        "high_perf_end": "15:30",
        "high_perf_days": [0, 1, 2, 3, 4],
        "use_trade_calendar": True,
        "idle_minutes": 1,
    }
    rules = pmb.normalize_schedules(cfg)
    assert len(rules) == 1
    assert rules[0]["mode"] == "normal"
    assert rules[0]["start"] == "08:00"
    assert rules[0]["end"] == "15:30"
    assert rules[0]["skip_holidays"] is True

    # 交易日盘前关键窗口（无常规规则覆盖时返回 standby，命中常规规则也返回 standby）
    st_pre = pmb.get_power_state(
        dt(2026, 12, 11, 8, 40),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_pre.mode == pmb.MODE_STANDBY

    # 交易日夜间进入 deep_low_power
    st_night = pmb.get_power_state(
        dt(2026, 12, 11, 22, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_night.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_night.is_low_power is True

    # 交易日盘中永远为 trading（除非显式强制低功耗规则）
    st_trade = pmb.get_power_state(
        dt(2026, 12, 11, 10, 15),
        cfg=cfg,
        is_trading_fn=lambda: True,
        is_trade_day_fn=lambda d: True,
    )
    assert st_trade.mode == pmb.MODE_TRADING
    assert st_trade.is_low_power is False


def test_lunch_eco_and_weekend_eco_three_state_mode():
    cfg = {
        "enabled": True,
        "idle_minutes": 1,
        "schedules": [
            pmb.make_preset_rule("lunch_eco"),
            pmb.make_preset_rule("weekend_eco"),
            pmb.make_preset_rule("trading_day"),
        ],
    }
    # 午休 12:00 -> deep_low_power
    st_lunch = pmb.get_power_state(
        dt(2026, 12, 11, 12, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_lunch.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_lunch.matched_rule == "午休节能"

    # 收盘结算关键窗 15:06 -> standby（保障 15:06 结算）
    st_eod = pmb.get_power_state(
        dt(2026, 12, 11, 15, 6),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_eod.mode == pmb.MODE_STANDBY

    # 周六 10:00 -> deep_low_power
    st_wknd = pmb.get_power_state(
        dt(2026, 12, 12, 10, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: False,
    )
    assert st_wknd.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_wknd.matched_rule == "周末节能"

    # 交易日盘前 08:35 -> standby（保障 init_tdx / 盘前体检）
    st_pre = pmb.get_power_state(
        dt(2026, 12, 11, 8, 35),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_pre.mode == pmb.MODE_STANDBY


def test_runtime_state_roundtrip_and_adaptive_helpers():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "power_plan_runtime_state.json"
        assert pmb.write_runtime_state("low", "guid-low", "switch", "午休节能", path=p) is True
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["mode"] == "low"
        assert data["rule_name"] == "午休节能"

    with mock.patch.object(pmb, "get_power_mode", return_value=pmb.MODE_DEEP_LOW_POWER):
        assert pmb.adaptive_interval_ms(250, 2000, 10000) == 10000
        assert pmb.adaptive_interval_sec(1.0, 5.0, 15.0) == 15.0
    with mock.patch.object(pmb, "get_power_mode", return_value=pmb.MODE_TRADING):
        assert pmb.adaptive_interval_ms(250, 2000, 10000) == 250
        assert pmb.adaptive_interval_sec(1.0, 5.0, 15.0) == 1.0


def test_manager_disabled_still_uses_offhours_deep_low_power():
    cfg = {"enabled": False}
    st_wknd = pmb.get_power_state(
        dt(2026, 12, 12, 10, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: False,
    )
    assert st_wknd.mode == pmb.MODE_DEEP_LOW_POWER
    st_pre = pmb.get_power_state(
        dt(2026, 12, 11, 8, 45),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_pre.mode == pmb.MODE_STANDBY


def test_hotkey_listener_stop_sets_event_without_error():
    import hotkey_rotator
    from PyQt6.QtCore import pyqtSignal, QObject

    class _Dummy(QObject):
        sig = pyqtSignal(int)

    d = _Dummy()
    listener = hotkey_rotator.HotkeyListener(d.sig, "INFO")
    listener.stop()
    assert listener.stop_event.is_set() is True


def test_no_bare_file_path_derivation_in_bridge():
    src = Path(pmb.__file__).read_text(encoding="utf-8")
    assert "os.path.dirname(os.path.dirname" not in src
    assert "os.getcwd()" not in src
