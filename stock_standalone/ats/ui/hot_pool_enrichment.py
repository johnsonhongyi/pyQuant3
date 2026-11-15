"""后台兼容旧写入端：复用已发布分钟与日线补展示证据，不改席位或通知。"""
import copy
import logging
import time
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


class LegacyEnricher:
    def __init__(self):
        self.version = None
        self.replay = self.context = None
        self.cache = {}
        self._last_view_key = self._last_view = None

    def enrich(self, state, now, replay=None, context=None):
        if state is None:
            self._last_view_key = self._last_view = None
            return state
        revision = getattr(state, "_ui_file_signature", None)
        identity = (state.current_trade_date, revision)
        if revision is not None and self._last_view_key == (identity, None):
            return self._last_view
        missing = [code for code, stock in state.seats.items()
                   if not stock.evidence.get("local_turnover") or not (stock.evidence.get("structure_strength") or {}).get("daily_turnover")]
        if not missing:
            self._last_view_key, self._last_view = ((identity, None), state) if revision is not None else (None, None)
            if self.version is not None:
                self.version = self.replay = self.context = None
                self.cache.clear()
            return state
        try:
            from ats.fusion.replay import DayReplay, default_cache_path, native_bar_volume_ratio
            from ats.fusion.context import DailyContext, _find_daily_path
            from ats.fusion.local_turnover import advance
            if replay is None or context is None:
                from ats.fusion.context import get_daily_context
                paths = [default_cache_path(), _find_daily_path()]
                version = tuple(_version(p) for p in paths)
                if revision is not None and self._last_view_key == (identity, version):
                    return self._last_view
                if version != self.version:
                    if self.version is None or self.version[0] != version[0]:
                        self.replay = DayReplay(cache_path=paths[0])
                    if self.version is None or self.version[1] != version[1]:
                        shared = get_daily_context()
                        self.context = (shared if self.version is None and paths[1] == getattr(shared, "path", None)
                                        else DailyContext(paths[1]))
                    self.cache.clear()
                    self.version = version
                replay, context = self.replay, self.context
            else:
                version = None
            self._last_view_key = self._last_view = None
            # Keep one as-of result per current seat; a large market must not flush itself every poll.
            for code in self.cache.keys() - state.seats.keys():
                del self.cache[code]
            read_day = getattr(replay, "_read_day", replay._slice_day)
            result = None
            enriched = 0
            for code in missing:
                stock = state.seats[code]
                rows = state.observation_history.get(code, [])
                quote_ts = float(stock.evidence.get("last_quote_ts") or stock.last_valid_ts or 0)
                day = rows[-1]["trade_date"] if rows else stock.trade_date
                asof = min(now, quote_ts) if quote_ts > 0 else now
                key = (code, day, asof if asof < time.time() - 86400 else quote_ts)
                cached = self.cache.get(code)
                if cached is None or cached[0] != key:
                    daily = (context.asof(code, day).get("daily_turnover_evidence") or {}) if context.ok else {}
                    series = read_day(code, day)
                    local, drawdown, peak = {}, None, 0.0
                    if series is not None:
                        ratio = native_bar_volume_ratio(series["volume"])
                        estimate = []
                        for i, stamp in enumerate(series["ts"]):
                            if stamp > asof:
                                break
                            px, volume = float(series["close"][i]), float(series["volume"][i])
                            if not np.isfinite(px) or px <= 0 or not np.isfinite(volume) or volume < 0:
                                continue
                            previous = local.get("last_price", float(series["open"][i]))
                            sign = 1 if px > previous else -1 if px < previous else 0
                            local = advance(local, dict(ts=float(stamp), price=px, volume=float(series["cum_vol"][i]),
                                bar_volume=volume, bar_open=float(series["open"][i]), ratio=float(ratio[i]),
                                source="minute_cache_published_proxy"), float(stamp))
                            estimate.append((float(stamp), sign * px * volume))
                            peak = max(peak, px)
                            drawdown = max(drawdown or 0, (peak-px)/peak*100)
                        if local:
                            local = {k:v for k,v in local.items() if k != "points"}
                            local.update(estimated_direction_amount_yuan=sum(value for stamp,value in estimate
                                         if local["last_ts"]-stamp <= 900),
                                         estimate_method="已发布价格×真实成交量的方向估算，非实际成交额或主力净额")
                    self.cache[code] = (key, local, daily, drawdown)
                else:
                    _, local, daily, drawdown = cached
                if not local and not daily:
                    continue
                if result is None:
                    result = state.create_ui_snapshot()
                target = copy.copy(result.seats[code])
                target.evidence = dict(target.evidence)
                strength = dict(target.evidence.get("structure_strength") or {})
                target.evidence["structure_strength"] = strength
                result.seats[code] = target
                if local and not target.evidence.get("local_turnover"):
                    target.evidence["local_turnover"] = dict(local)
                if daily and not strength.get("daily_turnover"):
                    strength["daily_turnover"] = dict(daily)
                history = result.observation_history.get(code)
                if history and history[-1]["trade_date"] == day:
                    history = list(history)
                    last_row = dict(history[-1])
                    saved = dict(last_row.get("strength") or {})
                    if local and not saved.get("local_turnover"):
                        saved["local_turnover"] = dict(local)
                    if daily and not saved.get("daily_turnover"):
                        saved["daily_turnover"] = dict(daily)
                    last_row["strength"] = saved
                    if drawdown is not None:
                        last_row["observed_max_drawdown_pct"] = max(last_row.get("observed_max_drawdown_pct", 0), drawdown)
                    history[-1] = last_row
                    result.observation_history[code] = history
                enriched += 1
            if result is not None:
                result.frame_diagnostics["legacy_enriched"] = enriched
                result.frame_diagnostics["writer_evidence_status"] = "legacy_writer"
            if revision is not None and version is not None:
                self._last_view_key, self._last_view = (identity, version), result or state
            return result or state
        except Exception:
            logger.warning("[HotPoolEnrichment] 历史补齐失败，保留原快照", exc_info=True)
            return state


def _version(path):
    try:
        st = Path(path).stat() if path else None
    except FileNotFoundError:
        st = None
    return (str(path), st.st_mtime_ns, st.st_size) if st else (str(path), 0, 0)
