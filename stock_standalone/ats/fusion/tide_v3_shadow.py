# -*- coding: utf-8 -*-
"""潮汐 V3 单写者影子生命周期，供 TK 行情旁路与离线回放共用。"""
from dataclasses import asdict, dataclass, replace
import json
import logging
import os
from pathlib import Path

import numpy as np
import pandas as pd

from ats.fusion.market_tide import MINUTES, SPLIT, TideSource
from ats.fusion.tide_l1_capture import extract_book
from ats.fusion.replay import MINUTE_PUBLICATION_LAG
from ats.persistence_lock import DirectoryBusy
from ats.resonance_funnel import V3RouteDecision, evaluate_v3_entry_routes, record_v3_shadow_decisions

log = logging.getLogger(__name__)


@dataclass
class Wave:
    decision: object
    expires: float
    day: str
    entered: bool = False
    exit_pending: bool = False
    price_seen: bool = False
    above_band: bool = False
    launch_amount: float = 0.0


class TideV3Lifecycle:
    def __init__(self):
        self.waves = {}
        self.closed = set()
        self.day = ''

    def snapshot(self):
        return {'day': self.day, 'closed': [list(key) for key in sorted(self.closed)],
                'waves': [asdict(wave) for wave in self.waves.values()]}

    def restore(self, state):
        self.day = state.get('day', '')
        self.closed = {tuple(key) for key in state.get('closed', ())}
        self.waves = {}
        for saved in state.get('waves', ()):
            fields = dict(saved)
            decision = V3RouteDecision(**fields.pop('decision'))
            self.waves[(decision.code, decision.wave_id)] = Wave(decision, **fields)

    def advance(self, day, ts, decisions, quotes, breaks=()):
        """只推进新证据，冻结原买区。未见真实卖一时只记录价格触带。"""
        if day != self.day:
            self.day = day
            self.closed.clear()
        events = []
        incoming = {(d.code, d.wave_id): d for d in decisions}
        for key, wave in list(self.waves.items()):
            old = wave.decision
            code = old.code
            row = quotes.get(code, {})
            px = row.get('trade', 0)
            invalid = (code in breaks or (0 < px < old.invalid_price)
                       or incoming.get(key, old).state in ('REVOKED', 'VETOED'))
            if wave.entered:
                if invalid and not wave.exit_pending:
                    wave.exit_pending = True
                    events.append(replace(old, state='EXIT_WATCH', reason='结构失效 · 持仓保护观察'))
                if wave.exit_pending and day > wave.day and row.get('bid1', 0) > 0 and row.get('bid1_vol', 0) > 0:
                    events.append(replace(old, state='SHADOW_EXIT', trigger_price=row['bid1'],
                                          reason='次交易日买一有量 · 影子离场'))
                    self.waves.pop(key)
                    self.closed.add(key)
                continue
            # 先撤销，再看触价。超时的同一波次不得在下一帧重新开启。
            if invalid or ts >= wave.expires or day != wave.day:
                state = 'REVOKED' if invalid else 'EXPIRED'
                events.append(replace(old, state=state, reason='结构失效' if invalid else '进场窗口到期'))
                self.waves.pop(key)
                self.closed.add(key)

        for key, decision in incoming.items():
            if key in self.closed or decision.code in breaks or decision.state in ('VETOED', 'REVOKED'):
                continue
            row = quotes.get(decision.code, {})
            wave = self.waves.get(key)
            if wave is None:
                if 0 < row.get('trade', 0) < decision.invalid_price:
                    continue
                if decision.state == 'MISSED' and not (0 < decision.buy_lo <= decision.buy_hi):
                    continue
                wave = self.waves[key] = Wave(decision, ts + 60 * decision.expire_min, day,
                                              above_band=row.get('trade', 0) > decision.buy_hi,
                                              launch_amount=row.get('sample_amount', 0))
                if decision.state in ('PRE_ARMED', 'MISSED'):
                    events.append(replace(decision, state='WAIT_PULLBACK' if decision.wait_first_pullback else decision.state))
            if wave.entered:
                continue
            old = wave.decision
            if old.state == 'PRE_ARMED' and decision.state in ('ACTIONABLE', 'MISSED'):
                wave.decision = old = replace(decision, buy_lo=old.buy_lo, buy_hi=old.buy_hi,
                                              invalid_price=old.invalid_price)
                wave.expires = ts + 60 * decision.expire_min
                wave.launch_amount = quotes.get(old.code, {}).get('sample_amount', 0)
                if decision.state == 'MISSED':
                    events.append(replace(old, state='WAIT_PULLBACK'))
            if decision.state == 'PRE_ARMED' or old.state not in ('MISSED', 'ACTIONABLE'):
                continue
            price, ask = row.get('trade', 0), row.get('ask1', 0)
            wave.above_band |= price > old.buy_hi
            has_book = ask > 0 and row.get('ask1_vol', 0) > 0
            shrink = 0 < row.get('sample_amount', 0) < wave.launch_amount
            verified = has_book and (old.state != 'MISSED' or old.route_type != 'tide_launch'
                                     or (wave.above_band and shrink))
            candidate = ask if has_book else price
            if old.buy_lo <= candidate <= old.buy_hi and candidate > 0:
                state = 'SHADOW_ENTRY' if verified else 'PRICE_ONLY'
                if verified and any(other.entered and k[0] == old.code for k, other in self.waves.items()):
                    continue
                if verified or not wave.price_seen:
                    wave.price_seen = True
                    wave.entered = verified
                    band = ('首回踩' if wave.above_band else '返回') if old.state == 'MISSED' else '确认'
                    evidence = '卖一有量' if verified else '缩量待验证' if has_book else '分钟价触带'
                    events.append(replace(old, state=state, trigger_price=candidate, ask1=ask,
                                          ask1_vol=row.get('ask1_vol', 0), quote_depth_missing=not has_book,
                                          reason=f'{band}价带 · {evidence}'))
        return events


def _positive(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return value if np.isfinite(value) and value > 0 else 0.0


class TideV3Workflow:
    def __init__(self):
        self.lifecycle = TideV3Lifecycle()
        self.day = ''
        self.sectors = {}
        self.by_code = {}
        self.qualification = {}

    @staticmethod
    def _bar_amounts(bars, field):
        names = bars.dtype.names or ()
        if field not in names:
            return np.full(len(bars), np.nan, dtype=np.float64)
        amounts = bars[field].astype(np.float64, copy=False)
        valid = np.isfinite(amounts) & (amounts >= 0)
        if field == 'amount':
            if not {'volume', 'low', 'high'}.issubset(names):
                return np.full(len(bars), np.nan, dtype=np.float64)
            volume = bars['volume']
            unit = amounts / np.maximum(volume, 1e-9)
            valid &= ((volume == 0) & (amounts == 0)) | (
                (volume > 0) & (unit >= bars['low'] * 0.95) & (unit <= bars['high'] * 1.05))
        return np.where(valid, amounts, np.nan)

    def _prior(self, model, cache, index):
        arr = cache.get(model.codes[index])
        arr_sig = (len(arr), int(arr['time'][-1])) if arr is not None and len(arr) > 0 else (0, 0)
        cached = self.qualification.get(index)
        if cached is not None and cached[0] == arr_sig:
            return cached[1]
        d0, profiles = False, []
        if arr is not None:
            end = np.searchsorted(arr['time'], model.start)
            prior = arr[max(0, end - 1200):end]
            dates = (prior['time'] + 28800) // 86400
            days = np.unique(dates)
            if len(days) >= 2:
                d1 = prior[dates == days[-1]]
                d2 = prior[dates == days[-2]]
                base, close = _positive(d2['close'][-1]), _positive(d1['close'][-1])
                d0 = bool(base and close / base >= 1.035)
            names = arr.dtype.names or ()
            amount_field = next((k for k in ('amount_yuan', 'amount') if k in names), None)
            if amount_field:
                for day in days[-3:]:
                    bars = prior[dates == day]
                    seconds = (bars['time'][1:] + 28800 + MINUTE_PUBLICATION_LAG) % 86400
                    amount = self._bar_amounts(bars[:-1], amount_field)
                    if len(amount) and np.isfinite(amount).all():
                        profiles.append((seconds, np.cumsum(amount)))
        result = (d0, tuple(profiles))
        self.qualification[index] = (arr_sig, result)
        return result

    def step(self, model, cache, slot, *, now=None, book=None, roles=None, regime=None, veto=None):
        ts = float(now if now is not None else model.start + int(MINUTES[slot]) * 60 + 59)
        if model.day != self.day:
            self.day = model.day
            self.sectors, self.qualification = {}, {}
            self.by_code = {c: i for i, c in enumerate(model.codes)}
            for sid, group in enumerate(model.groups):
                for index in group:
                    self.sectors.setdefault(int(index), []).append(sid)
        structure = model.structure
        minute = int((ts - model.start) // 60)
        hhmm = minute // 60 * 100 + minute % 60
        continuous = 935 <= hhmm <= 1130 or 1300 <= hhmm <= 1456
        pq = structure.stock_wave[slot]
        price = model.prices[slot]
        pct = model.day_pct_stock[slot]
        current = np.isfinite(price) & np.isfinite(pct) & (ts - model.start - structure._seen[slot] <= 540)
        fresh = current & (structure._seen[slot] >= int(MINUTES[slot]) * 60 - 240)
        seconds = MINUTES[slot] * 60
        recent = (pq >= 0) & (MINUTES[slot] - MINUTES[np.maximum(pq, 0)] <= 8)
        active = {self.by_code[c] for c, _ in self.lifecycle.waves if c in self.by_code}
        candidates = set(np.flatnonzero(fresh & recent & (structure.stock_score[slot] >= 22))) | active
        if hhmm >= 1000 and continuous:
            supp = model.prev_low
            candidates.update(np.flatnonzero(fresh & np.isfinite(supp) & (supp > 0)
                                             & (price >= supp * 0.985) & (price <= supp * 1.015)))
        quotes, contexts, broken = {}, {}, set()
        for index in sorted(candidates):
            code = model.codes[index]
            veto_ts, veto_reason = (veto or {}).get(code, (0, ''))
            if structure.stock_phase[slot, index] == 4 or (veto_reason and 0 <= ts - veto_ts <= 120):
                broken.add(code)
            if not current[index] or (model.stamps[slot, index] < 0 and not (book and code in book)):
                continue
            row = quotes[code] = dict(trade=float(price[index]), pct=float(pct[index]), name=model.names[index],
                                      vwap=_positive(model.vwap_today[slot, index]),
                                      sample_amount=_positive(model.raw_amt[slot, index]),
                                      open=_positive(model.day_open[index]),
                                      vol_ratio=_positive(model.stock_vol_ratio[slot, index]))
            seen = int(structure._seen[slot, index])
            if book and code in book and seen >= 0:
                depth = book[code]
                if (0 <= ts - depth['ts'] <= 25
                        and ts - model.start - seen <= 60
                        and abs(depth['ts'] - model.start - seen) <= 60):
                    row.update({k: depth[k] for k in ('ask1', 'ask1_vol', 'bid1', 'bid1_vol')})
            if not continuous or not fresh[index]:
                continue
            memberships = self.sectors.get(index)
            if not memberships:
                continue
            sid = memberships[0]
            phase = int(structure.stock_phase[slot, index])
            role = (roles or {}).get(code, {})
            wave = int(pq[index])
            routes = []
            ctx = {
                'routes': routes,
                'name': model.names[index],
                'open_low': bool(int(model.open_low_stock[slot, index]) & 1),
                'stock_anomaly': float(model.stock_anomaly[slot, index]) if np.isfinite(model.stock_anomaly[slot, index]) else 0.0,
                'stock_anomaly_flags': int(model.stock_anomaly_flags[slot, index]),
            }
            if wave >= 0 and recent[index] and phase != 4:
                capacity = bool(role.get('is_capacity_core'))
                for launch_sid in memberships:
                    if structure.sector_phase[slot, launch_sid] not in (2, 3):
                        continue
                    group = model.groups[launch_sid]
                    times = pq[group[group != index]]
                    gap = MINUTES[times[times >= 0]] - MINUTES[wave]
                    peers = int(((gap >= 0) & (gap <= 5)).sum())
                    ahead = int(((gap >= -5) & (gap <= 0)).sum())
                    if not capacity and (peers < 3 or ahead > 1):
                        continue
                    routes.append('tide_launch')
                    ctx.update(tide_confirmed=True, role_label='容量核心' if capacity else '排头兵',
                               breakout_price=float(structure.stock_trigger[slot, index]),
                               invalid_price=float(structure.stock_support[slot, index]),
                               wave_id=f'{model.day}:B:{wave}')
                    break
            if hhmm >= 1000:
                support_ctx = {'routes': []}
                self._support_context(model, cache, slot, index, sid, row, support_ctx, role, seconds)
                for route in support_ctx['routes']:
                    routes.append(route)
                    if routes[0] == 'tide_launch':
                        support_ctx['wave_id'] = ctx['wave_id']
                    support_ctx['breakout_price'] = support_ctx['support_anchor']
                    support_ctx['invalid_price'] = support_ctx['support_anchor'] * 0.995
                    ctx.setdefault('route_contexts', {})[route] = support_ctx
            if routes:
                contexts[code] = ctx
        decisions = evaluate_v3_entry_routes(pd.DataFrame.from_dict(quotes, orient='index'), contexts,
                                              regime, veto, ts, hhmm) if contexts else []
        return self.lifecycle.advance(model.day, ts, decisions, quotes, broken)

    def _support_context(self, model, cache, slot, index, sid, row, ctx, role, seconds):
        support = _positive(model.prev_low[index])
        if not support or not support * 0.965 <= row['trade'] <= support * 1.015:
            return
        d0, profiles = self._prior(model, cache, index)
        if not (d0 or role.get('is_capacity_core')) or len(profiles) < 2:
            return
        history = [(count, cum[count - 1]) for stamps, cum in profiles
                   if (count := np.searchsorted(stamps, seconds, side='right')) > 0]
        if len(history) < 2:
            return
        # 槽记录的是可见时刻。按已封口的观测戳取回原 bar，不混用该槽较新 tick 的量额或价格。
        completed = model.completed_cache_stamps[:slot + 1, index]
        slots = np.flatnonzero(completed >= 0)
        if not len(slots):
            return
        series = cache.get(model.codes[index])
        if series is None or not len(series):
            return
        names = series.dtype.names or ()
        amount_field = 'amount_yuan' if 'amount_yuan' in names else ('amount' if 'amount' in names else None)
        if amount_field is None or not {'time', 'close', 'low', 'volume'}.issubset(names):
            return
        times = series['time']
        bar_times = model.start + completed[slots].astype(np.int64) - 59
        positions = np.searchsorted(times, bar_times)
        present = positions < len(series)
        slots, positions, bar_times = slots[present], positions[present], bar_times[present]
        exact = times[positions] == bar_times
        slots = slots[exact]
        bars = series[positions[exact]]
        if not len(bars):
            return
        amounts = self._bar_amounts(bars, amount_field)
        volume = bars['volume']
        unit_px = amounts / np.maximum(volume, 1e-9)
        known = np.isfinite(amounts) & ~((volume > 0) & (
            (unit_px < bars['close'] * 0.70) | (unit_px > bars['close'] * 1.30)))
        samples, references = zip(*history)
        if min(references) <= 0 or np.count_nonzero(known) < max(3, 0.7 * np.median(samples)):
            return
        ratio = float(amounts[known].sum() / np.median(references))
        if ratio > 0.85:
            return
        slot_lows = model.raw_low[:slot + 1, index].astype(np.float64, copy=True)
        bar_lows_all = bars['low'].astype(np.float64, copy=False)
        ok_bar_low = np.isfinite(bar_lows_all) & (bar_lows_all > 0)
        if ok_bar_low.any():
            s_ok = slots[ok_bar_low]
            bl_ok = bar_lows_all[ok_bar_low]
            cur_ok = slot_lows[s_ok]
            # 优先采用完整 bar 的精确 float64 最低价；仅当同槽实时报价严格创出更低价（超过 float32 截断噪声 1e-4）时保留实时更低价
            keep_live_lower = np.isfinite(cur_ok) & (cur_ok > 0) & (cur_ok < bl_ok - 1e-4)
            slot_lows[s_ok] = np.where(keep_live_lower, cur_ok, bl_ok)
        valid_lows = slot_lows[np.isfinite(slot_lows) & (slot_lows > 0)]
        if not len(valid_lows):
            return
        low = float(valid_lows.min())
        row['low'] = low
        relative = row['pct'] - model.day_pct[slot, sid]
        if not np.isfinite(relative):
            return
        ctx.update(support_anchor=support, d0_anomaly=d0, is_capacity_core=bool(role.get('is_capacity_core')),
                   same_clock_amt_ratio=ratio, rel_vs_sector=relative)
        half_start = SPLIT if slot >= SPLIT else 0
        if low >= support * 0.995:
            ctx['routes'].append('hold_support')
            ctx.setdefault('wave_id', f'{model.day}:A1')
            ctx['support_confirmed'] = (
                relative >= 0 and slot > half_start and np.isfinite(model.day_pct[slot - 1, sid])
                and model.day_pct[slot, sid] < model.day_pct[slot - 1, sid]
                and row['trade'] >= support
            )
        else:
            ctx['routes'].append('reclaim')
            ctx.setdefault('wave_id', f'{model.day}:A2')
            ctx['max_breach_pct'] = (1 - low / support) * 100
            last_two = np.flatnonzero(slots >= half_start)[-2:]
            if len(last_two) == 2:
                marks = completed[slots[last_two]]
                bar_lows = bars['low'][last_two]
                confirmed = (marks[1] - marks[0] == 60 and (marks % 60 == 59).all()
                             and (bars['close'][last_two] >= support).all()
                             and np.isfinite(bar_lows).all() and (bar_lows > 0).all()
                             and bar_lows[1] > bar_lows[0])
                ctx.update(reclaim_confirm_bars=2 if confirmed else 0, higher_low=bool(confirmed))


class TideV3LiveWorker:
    def __init__(self, state_path=None, memory_cache_provider=None, enable_tdx=True, on_confirmed=None,
                 capture_l1=False):
        self.source = TideSource(
            include_signals=False,
            memory_cache_provider=memory_cache_provider,
            enable_tdx=enable_tdx,
            max_cached_days=1,
        )
        self.workflow = TideV3Workflow()
        if state_path is None:
            from sys_utils import get_app_root
            state_path = Path(get_app_root()) / 'logs' / 'signal_tracking' / 'v3-shadow' / 'tk-state.json'
        self.state_path = Path(state_path)
        self.on_confirmed = on_confirmed
        self.capture_l1 = capture_l1

    def _step_and_record(self, model, now, day, book, roles, regime, veto):
        from ats.fusion.iteration import _atomic_json
        from ats.persistence_lock import directory_write_lock

        confirmed = []
        fresh_batch = None
        with directory_write_lock(self.state_path.parent, timeout=0.05):
            state = json.loads(self.state_path.read_text(encoding='utf-8')) if self.state_path.is_file() else {}
            pending = state.get('pending', [])
            if now > state.get('ts', 0):
                self.workflow.lifecycle.restore(state.get('lifecycle', {}))
                decisions = self.workflow.step(model, self.source.cache, model.latest, now=now,
                                               book=book, roles=roles, regime=regime, veto=veto)
                lifecycle = self.workflow.lifecycle.snapshot()
                if decisions:
                    fresh_batch = {'day': day, 'ts': now, 'events': [asdict(decision) for decision in decisions]}
                    pending.append(fresh_batch)
                if decisions or lifecycle != state.get('lifecycle'):
                    state = {'ts': now, 'lifecycle': lifecycle, 'pending': pending}
                    _atomic_json(str(self.state_path), state)
            # 先保留待写事件，再追加台账。中断后用相同事件 ID 重试。
            remaining = []
            for item in pending:
                events = [V3RouteDecision(**event) for event in item['events']]
                written = record_v3_shadow_decisions(events, item['day'], owner='tk_v3_shadow', now_ts=item['ts'])
                if written != len(events):
                    remaining.append(item)
                elif item is fresh_batch:
                    confirmed.extend(event for event in events if event.state == 'SHADOW_ENTRY')
            if remaining != pending:
                state['pending'] = remaining
                _atomic_json(str(self.state_path), state)
        if self.on_confirmed:
            for event in confirmed:
                depth = book.get(event.code)
                if depth:
                    self.on_confirmed(event, depth['ts'])

    def run(self, frame, now, day, roles, regime, veto):
        try:
            self.source.refresh(day, frame, now_ts=now, publish=False)
            model = self.source.model
            if model is None or model.day != day or model.latest < 0:
                return
            book = extract_book(frame, now, day, model.start)
            try:
                self._step_and_record(model, now, day, book, roles, regime, veto)
            finally:
                if self.capture_l1:
                    from ats.fusion.tide_l1_capture import write_batch

                    write_batch(self.state_path.parent / 'l1', frame, now, day, book, roles, regime, veto,
                                f'tk-{os.getpid()}')
        except DirectoryBusy:
            return
        except Exception:
            log.exception('V3 影子旁路刷新失败')
