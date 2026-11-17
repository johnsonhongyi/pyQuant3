"""FusionShadow live quote quantity and ratio contracts."""
from types import SimpleNamespace
import threading

import pandas as pd
import pytest

import ats.fusion.context as context_module
import ats.fusion.shadow as shadow_module
from ats.fusion.hot_pool import evaluate_10v_quality
from ats.fusion.adapter import today_str


class _CaptureHotPool:
    def __init__(self):
        self._state_lock = threading.RLock()
        self.config = SimpleNamespace(min_valid_members=1)
        self.market_evidence = {}
        self.captured = None

    def step_frame(self, **kwargs):
        self.captured = kwargs


def _drive(frame, monkeypatch, tmp_path, now):
    shadow = shadow_module.FusionShadow(root=str(tmp_path))
    capture = _CaptureHotPool()
    shadow.hot_pool = capture
    shadow._hot_pool_seeded_day = today_str(now)
    shadow._last_hot_pool_save_ts = now
    monkeypatch.setattr(context_module, "get_daily_context", lambda: SimpleNamespace(ok=False))
    shadow.step_hot_pool(frame, now)
    assert capture.captured is not None
    return capture.captured["quotes_map"]["000001"]


def _base_frame(now, **columns):
    values = {
        "trade": [10.5], "percent": [1.2], "timestamp": [now],
        "low": [10.0], "high": [11.0], "open": [10.1],
    }
    values.update(columns)
    return pd.DataFrame(values, index=["000001"])


@pytest.mark.parametrize("metadata", [{"timel": [1.0]}, {"server_ts": [float("nan")]},
                                      {"timestamp": [1.0]}])
def test_exchange_ticktime_is_not_hidden_by_cache_or_missing_metadata(monkeypatch, tmp_path, metadata):
    now = 1794277412.0
    frame = _base_frame(now, ticktime=[pd.Timestamp.fromtimestamp(now)], **metadata)
    quote = _drive(frame, monkeypatch, tmp_path, now)
    assert quote["ts"] == now
    assert quote["timestamp_source"] == "ticktime"


def test_old_exchange_tick_cannot_be_freshened_by_cache_time(monkeypatch, tmp_path):
    now = 1794277412.0
    frame = _base_frame(now, ticktime=[pd.Timestamp.fromtimestamp(now - 86400)], timel=[now])
    quote = _drive(frame, monkeypatch, tmp_path, now)
    from ats.fusion.hot_pool import quote_is_fresh
    assert quote["ts"] == now - 86400
    assert not quote_is_fresh(quote, now)


def test_short_ticktime_preserves_source_trade_date(monkeypatch, tmp_path):
    now = 1794277412.0
    previous = pd.Timestamp.fromtimestamp(now - 86400)
    frame = _base_frame(now, ticktime=[previous.strftime("%H:%M:%S")],
                        dt=[previous.strftime("%Y-%m-%d")])
    quote = _drive(frame, monkeypatch, tmp_path, now)
    assert quote["ts"] == now - 86400


def test_ratio_turnover_is_not_used_as_volume_ratio(monkeypatch, tmp_path):
    now = 1794200000.0
    quote = _drive(_base_frame(now, vol=[100000], ratio=[4.2]), monkeypatch, tmp_path, now)

    assert quote["ratio"] == 0.0
    assert quote["ratio_source"] == "turnover_pct_unusable_for_volume_ratio"
    assert quote["turnover_pct"] == pytest.approx(4.2)
    assert quote["volume"] == 100000
    assert quote["volume_source"] == "vol"


def test_explicit_vol_ratio_precedes_turnover_ratio(monkeypatch, tmp_path):
    now = 1794200000.0
    quote = _drive(_base_frame(now, vol=[100000], ratio=[4.2], vol_ratio=[1.7],
                              volume_ratio=[2.1]), monkeypatch, tmp_path, now)

    assert quote["ratio"] == pytest.approx(1.7)
    assert quote["ratio_source"] == "vol_ratio"
    assert quote["turnover_pct"] == pytest.approx(4.2)


def test_real_vol_allows_legacy_virtual_volume_ratio_fallback(monkeypatch, tmp_path):
    now = 1794200000.0
    quote = _drive(_base_frame(now, vol=[120000], volume=[1.4]), monkeypatch, tmp_path, now)

    assert quote["volume"] == 120000
    assert quote["volume_source"] == "vol"
    assert quote["ratio"] == pytest.approx(1.4)
    assert quote["ratio_source"] == "legacy_virtual_volume_ratio"


def test_virtual_volume_without_real_amount_does_not_become_dynamic_10v_volume(monkeypatch, tmp_path):
    now = 1794200000.0
    quote = _drive(_base_frame(now, volume=[1.4]), monkeypatch, tmp_path, now)

    assert quote["volume"] == 0.0
    assert quote["volume_source"] == "unavailable"
    daily = {"vwap10": 10.0, "vwap_prev9_value": 90000.0, "vwap_prev9_volume": 9000.0}
    obs = {"freshness": "same_day", "trade_date": today_str(now),
           "vwap": {"timing": {"freshness": "same_day"}}}
    quality = evaluate_10v_quality(daily, obs, today_str(now),
                                   today_vwap=quote["vwap"], today_volume=quote["volume"],
                                   evaluated_at=now)

    assert quality.dynamic_10v_usable is False


def test_lot_quantity_inferred_from_amount_is_normalized_to_shares(monkeypatch, tmp_path):
    now = 1794200000.0
    quote = _drive(_base_frame(now, volume=[1000], amount=[10500000.0], low=[100.0],
                              high=[110.0], trade=[105.0]), monkeypatch, tmp_path, now)

    assert quote["volume"] == 100000
    assert quote["volume_source"] == "volume_amount_vwap_lots_normalized"
    assert quote["vwap"] == pytest.approx(105.0)


def test_ratio_column_can_be_legacy_volume_ratio_only_with_explicit_frame_semantics(monkeypatch, tmp_path):
    now = 1794200000.0
    frame = _base_frame(now, vol=[100000], ratio=[1.6])
    frame.attrs["ratio_semantics"] = "volume_ratio"
    quote = _drive(frame, monkeypatch, tmp_path, now)

    assert quote["ratio"] == pytest.approx(1.6)
    assert quote["ratio_source"] == "ratio_attr_volume_ratio"
    assert quote["turnover_pct"] is None


def test_volume_unit_does_not_rescale_separate_real_vol_column(monkeypatch, tmp_path):
    now = 1794200000.0
    frame = _base_frame(now, vol=[100000], volume=[1.4], amount=[1050000.0])
    frame.attrs["volume_unit"] = "lots"
    quote = _drive(frame, monkeypatch, tmp_path, now)
    assert quote["volume"] == 100000
    assert quote["vwap"] == pytest.approx(10.5)


def test_explicit_share_unit_is_not_overridden_by_amount_inference(monkeypatch, tmp_path):
    now = 1794200000.0
    frame = _base_frame(now, vol=[1000], amount=[1050000.0])
    frame.attrs["vol_unit"] = "shares"
    quote = _drive(frame, monkeypatch, tmp_path, now)
    assert quote["volume"] == 1000
    assert quote["vwap"] == 0.0


def test_zero_real_vol_cannot_fall_back_to_virtual_volume(monkeypatch, tmp_path):
    now = 1794200000.0
    frame = _base_frame(now, vol=[0], volume=[1.4], amount=[1470.0])
    frame.attrs["volume_unit"] = "lots"
    quote = _drive(frame, monkeypatch, tmp_path, now)
    assert quote["volume"] == 0.0
    assert quote["volume_source"] == "unavailable"


def test_ambiguous_virtual_volume_cannot_be_validated_by_coincidental_amount(monkeypatch, tmp_path):
    now = 1794200000.0
    frame = _base_frame(now, volume=[1.4], amount=[1470.0])
    quote = _drive(frame, monkeypatch, tmp_path, now)
    assert quote["volume"] == 0.0
    assert quote["vwap"] == 0.0
