# -*- coding: utf-8 -*-
"""潮汐时间结构。按可见槽累积，收盘结果不反填盘中。"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
import logging
from pathlib import Path
import sqlite3

import numpy as np


STOCK_PHASES = ('—', '起势观察', '强势延续', '回踩观察', '结构转弱', '近涨幅边界')
SECTOR_PHASES = ('—', '开始扩散', '扩散确认', '强势延续', '扩散转弱')
STOCK_TIERS = ('—', '起势', '承接确认', '延续', '偏离', '失效', '回踩待证')
SECTOR_TIERS = ('—', '起势扩散', '扩散确认', '延续', '扩散降温', '扩散失效')
_STOCK_RANK_ADJUST = np.array((-16, 8, 12, 3, -34, -60, -6), dtype=np.float32)
_SECTOR_RANK_ADJUST = np.array((-12, 8, 12, 3, -22, -42), dtype=np.float32)
SIGNAL_LABELS = {'P0_PROTECT': '系统保护', 'P1_ACTION': '系统P1', 'P2_WATCH': '系统观察',
                 'FUSION': '融合共振', 'VETO': '融合否决', 'SHADOW': 'V3影子'}
SIGNAL_ORDER = {'P0_PROTECT': 5, 'VETO': 4, 'P1_ACTION': 3, 'P2_WATCH': 2, 'SHADOW': 2, 'FUSION': 1}
log = logging.getLogger(__name__)


def _positive_score(values, scale):
    values = np.maximum(0, np.nan_to_num(values, nan=0.0))
    return values / (values + scale)


def _market_scale(values, mask, floor, cap):
    sample = values[mask & np.isfinite(values)]
    if len(sample) < 48:
        return floor
    return float(np.clip(np.median(np.abs(sample)) * 1.6, floor, cap))


class TideStructure:
    def __init__(self, stock_shape, sector_shape, codes):
        self.stock_score = np.full(stock_shape, np.nan, dtype=np.float32)
        self.stock_structure = self.stock_score.copy()
        self.stock_timing = self.stock_score.copy()
        self.stock_tier = np.zeros(stock_shape, dtype=np.uint8)
        self.stock_first = np.full(stock_shape, -1, dtype=np.int16)
        self.stock_phase = np.zeros(stock_shape, dtype=np.uint8)
        self.stock_support = np.full(stock_shape, np.nan, dtype=np.float32)
        self.stock_trigger = np.full(stock_shape, np.nan, dtype=np.float32)
        self.stock_setup_vwap = np.full(stock_shape, np.nan, dtype=np.float32)
        self.stock_wave = np.full(stock_shape, -1, dtype=np.int16)
        self.stock_drawdown = np.full(stock_shape, np.nan, dtype=np.float32)
        self.sector_score = np.full(sector_shape, np.nan, dtype=np.float32)
        self.sector_structure = self.sector_score.copy()
        self.sector_timing = self.sector_score.copy()
        self.sector_tier = np.zeros(sector_shape, dtype=np.uint8)
        self.sector_lead = np.full(sector_shape, -1, dtype=np.int32)
        self.sector_follow = np.zeros(sector_shape, dtype=bool)
        self.sector_first = np.full(sector_shape, -1, dtype=np.int16)
        self.sector_phase = np.zeros(sector_shape, dtype=np.uint8)
        self.sector_peers = np.zeros(sector_shape, dtype=np.int16)
        self._seen = np.full(stock_shape, -1, dtype=np.int32)
        self._peak = np.full(stock_shape, np.nan, dtype=np.float32)
        self._broken = np.zeros(stock_shape, dtype=bool)
        self._wave_samples = np.zeros(stock_shape, dtype=np.uint8)
        self._wave_wins = np.zeros(stock_shape, dtype=np.uint8)
        self._diffusion_clock = np.zeros(sector_shape, dtype=np.int16)
        self._ignition_clock = np.full(sector_shape, -1, dtype=np.int16)
        self._coverage = np.full(sector_shape, np.nan, dtype=np.float32)
        self._near_limit = np.array([
            19.2 if code.startswith(('300', '301', '688', '689')) else 29.0 if code.startswith('920') else 9.3
            for code in codes
        ], dtype=np.float32)

    def update(self, model, t, session_start, seen, now_sec):
        px, pct = model.prices[t], model.day_pct_stock[t]
        vb, relative = model.vwap_bias_stock[t], model.cum_strength[t]
        pulse = np.nan_to_num(model.strength[t], nan=0.0)
        vwap = model.vwap_today[t]
        valid = np.isfinite(px) & np.isfinite(vb) & np.isfinite(relative)
        fresh = valid & (seen >= now_sec - 540)
        prev = max(0, t - 1)
        prior_seen = self._seen[prev] if t else -1
        new = fresh & (seen > prior_seen)
        self._seen[t] = np.maximum(prior_seen, np.where(valid, seen, -1))
        start = max(session_start, t - 20)
        recent = model.prices[start:t]
        if len(recent):
            floor = np.min(np.where(np.isfinite(recent), recent, np.inf), axis=0)
            local_floor = np.min(np.where(np.isfinite(recent[-7:]), recent[-7:], np.inf), axis=0)
            ceiling = np.max(np.where(np.isfinite(recent[-5:]), recent[-5:], -np.inf), axis=0)
        else:
            floor = np.full_like(px, np.inf)
            local_floor = floor
            ceiling = np.full_like(px, -np.inf)
        with np.errstate(divide='ignore', invalid='ignore'):
            rebound = np.where(np.isfinite(floor), (px / floor - 1) * 100, 0)
        pulse_scale = _market_scale(pulse, fresh, 0.32, 0.9)
        relative_scale = _market_scale(relative, fresh, 0.18, 1.25)
        vb_scale = _market_scale(vb, fresh, 0.35, 1.3)

        old_first = self.stock_first[prev] if t else self.stock_first[t]
        old_support = self.stock_support[prev] if t else self.stock_support[t]
        old_trigger = self.stock_trigger[prev] if t else self.stock_trigger[t]
        old_peak = self._peak[prev] if t else self._peak[t]
        was_broken = self._broken[prev] if t else self._broken[t]
        setup = (
            new & (vb >= 0.09) & (relative >= relative_scale * 0.40)
            & ((pulse >= pulse_scale) | ((rebound >= max(0.85, 1.6 * pulse_scale)) & (pulse >= 0)))
            & ((pct >= 0.30) | (rebound >= 1.25))
        )
        # 前波破位后的新启动重新冻结观察位，首见时间仍保留。
        old_wave = self.stock_wave[prev] if t else self.stock_wave[t]
        new_wave = setup & ((old_first < 0) | was_broken)
        first = np.where((old_first < 0) & setup, t, old_first)
        self.stock_first[t] = first
        support = np.where(new_wave, np.maximum(np.minimum(floor, px), vwap * 0.995), old_support)
        trigger = np.where(new_wave, np.where(np.isfinite(ceiling), np.minimum(ceiling, px), px), old_trigger)
        peak = np.where(new_wave, px, np.fmax(old_peak, np.where(valid & (first >= 0), px, np.nan)))
        self.stock_support[t], self.stock_trigger[t], self._peak[t] = support, trigger, peak
        self.stock_wave[t] = np.where(new_wave, t, old_wave)
        self.stock_setup_vwap[t] = np.where(new_wave, vwap, self.stock_setup_vwap[prev])
        launch_seen = self._seen[np.maximum(self.stock_wave[t], 0), np.arange(len(px))]
        with np.errstate(divide='ignore', invalid='ignore'):
            drawdown = (1 - px / peak) * 100
        self.stock_drawdown[t] = np.where(valid, drawdown, np.nan)
        tracked = fresh & (first >= 0)
        broken = (tracked & ((px < support) | ((vb < -0.55) & (drawdown >= 1.25)))) | (was_broken & ~new_wave)
        self._broken[t] = broken
        near_boundary = fresh & np.isfinite(model.prev_close) & (model.prev_close > 0) & (pct >= self._near_limit)
        self.stock_phase[t] = np.select(
            [tracked & broken, near_boundary, tracked & (drawdown >= 0.7),
             tracked & (seen > launch_seen), tracked],
            [4, 5, 3, 2, 1],
        )
        samples = np.where(new_wave, 1, np.minimum(self._wave_samples[prev] + new, 100))
        improves = new & (px > model.prices[prev]) & (vb >= -0.10)
        wins = np.where(new_wave, 1, np.minimum(self._wave_wins[prev] + improves, 100))
        self._wave_samples[t] = np.where(tracked, samples, self._wave_samples[prev])
        self._wave_wins[t] = np.where(tracked, wins, self._wave_wins[prev])
        short_start = max(session_start, t - 12)
        short_alpha = relative - model.cum_strength[short_start]
        short_alpha = np.where(np.isfinite(short_alpha), short_alpha, pulse)
        with np.errstate(divide='ignore', invalid='ignore'):
            moves = np.diff(model.prices[short_start:t + 1], axis=0) / model.prices[short_start:t] * 100
        moves = np.where(np.isfinite(moves), moves, 0)
        efficiency = np.minimum(np.maximum(moves.sum(axis=0) / np.maximum(np.abs(moves).sum(axis=0), pulse_scale), 0.0), 1.0)
        risk_distance = np.where(tracked & (support > 0), (px / support - 1) * 100, np.maximum(vb, 0))
        local_distance = np.where(np.isfinite(local_floor), (px / local_floor - 1) * 100, np.maximum(vb, 0))
        compact = 1 / (1 + np.maximum(risk_distance, 0) / max(0.7, 1.35 * pulse_scale))
        healthy = 1 / (1 + np.where(np.isfinite(drawdown), drawdown, 1.5) / max(0.6, 1.5 * pulse_scale))
        structure = (
            25 * _positive_score(short_alpha, pulse_scale) + 16 * _positive_score(relative, max(0.6, relative_scale))
            + 18 * efficiency + 16 * healthy + 15 * compact
            + 10 * np.minimum(np.maximum((vb + 0.3) / 0.6, 0.0), 1.0)
        )
        wave_age = t - self.stock_wave[t]
        early = tracked & (self.stock_wave[t] >= session_start) & (wave_age <= 5)
        rebound_good = (tracked & (self.stock_phase[t] == 3) & (vb >= -0.10)
                        & ((improves & (pulse > -pulse_scale * 0.25)) | (~new & (self.stock_tier[prev] == 2))))
        extended = near_boundary | (tracked & ((vb >= max(2.0, 2.5 * vb_scale))
                                               | (local_distance >= max(2.5, 3.4 * pulse_scale))))
        timing = (
            26 * _positive_score(pulse, pulse_scale) + 14 * _positive_score(short_alpha, pulse_scale)
            + 22 * early * np.minimum(np.maximum(1 - wave_age / 9, 0.0), 1.0)
            + 20 * np.where(tracked, (wins + 1) / (samples + 3), 0)
            + 18 * np.where(rebound_good, 1.0, compact)
        )
        # 报价过旧不会继续抬高时间分；失效留在复盘表，退出进场梯队。
        timing *= np.minimum(np.maximum(1 - np.maximum(0, now_sec - seen - 180) / 480, 0.0), 1.0)
        self.stock_tier[t] = np.select(
            [tracked & broken, extended, rebound_good, early, tracked & (self.stock_phase[t] == 3),
             tracked & (samples >= 2)],
            [5, 4, 2, 1, 6, 3],
        )
        self.stock_structure[t] = np.where(fresh, structure, np.nan)
        self.stock_timing[t] = np.where(fresh, timing, np.nan)
        self.stock_score[t] = np.where(fresh, 0.58 * structure + 0.42 * timing, np.nan)
        self._update_sectors(model, t, session_start, fresh, new, setup, pulse, pulse_scale, relative_scale)

    def _update_sectors(self, model, t, session_start, fresh, new, setup, pulse, pulse_scale, relative_scale):
        stock, sid = model.stock_ids, model.sector_ids
        n = len(model.groups)
        relative, vb = model.cum_strength[t], model.vwap_bias_stock[t]
        # 需要独立股票响应，最大贡献股从扩散超额中剔除。
        responders = fresh & (relative > max(0.12, relative_scale * 0.48)) & (vb >= 0.12)
        alpha_stk = np.where(fresh, np.where(np.isfinite(relative), relative, 0.0), 0.0).astype(np.float32)
        alpha = alpha_stk[stock]
        started_stk = (setup | (new & responders & (pulse >= pulse_scale)))
        if hasattr(model, 'sector_sum_batch'):
            X4 = np.column_stack((
                responders.astype(np.float32),
                fresh.astype(np.float32),
                alpha_stk,
                started_stk.astype(np.float32),
            ))
            S4 = model.sector_sum_batch(X4)
            peers = S4[:, 0]
            fresh_n = S4[:, 1]
            total = S4[:, 2]
            started = S4[:, 3]
        elif hasattr(model, 'sector_sum'):
            peers = model.sector_sum(responders[stock].astype(np.float64))
            fresh_n = model.sector_sum(fresh[stock].astype(np.float64))
            total = model.sector_sum(alpha.astype(np.float64))
            started = model.sector_sum(started_stk[stock].astype(np.float64))
        else:
            peers = np.bincount(sid, weights=responders[stock], minlength=n)
            fresh_n = np.bincount(sid, weights=fresh[stock], minlength=n)
            total = np.bincount(sid, weights=alpha, minlength=n)
            started = np.bincount(sid, weights=started_stk[stock], minlength=n)
        alpha_inf = np.where(fresh[stock], alpha, np.float32(-np.inf))
        highest = model.sector_max(alpha_inf, default=-np.inf) if hasattr(model, 'sector_max') else np.full(n, -np.inf, dtype=np.float32)
        if not hasattr(model, 'sector_max'):
            np.maximum.at(highest, sid, alpha_inf)
        ex_lead = (total - highest) / np.maximum(fresh_n - 1, 1)
        breadth = peers / np.maximum(fresh_n, 1)
        eligible = (fresh_n >= 8) & (fresh_n >= 0.70 * model.sizes)
        market_response = responders.sum() / max(1, fresh.sum())
        spread_floor = min(0.52, max(0.33, float(market_response) + 0.08))
        spreads = eligible & (peers >= 4) & (breadth >= spread_floor) & (ex_lead > 0.12)
        prev = max(0, t - 1)
        old_coverage = self._coverage[max(session_start, t - 5)]
        expansion = np.where(np.isfinite(old_coverage), breadth - old_coverage, 0)
        self._coverage[t] = np.where(eligible, breadth, np.nan)
        starts_now = (
            eligible & (peers >= 4) & (started >= np.maximum(2, 0.04 * fresh_n))
            & (ex_lead >= max(0.035, 0.06 * relative_scale))
            & ((expansion >= 0.035) | (breadth >= 0.22))
        )
        ignition_clock = self._ignition_clock[prev] if t > session_start else -1
        ignition_clock = np.where(starts_now, t, ignition_clock)
        self._ignition_clock[t] = ignition_clock
        ignition = eligible & (ignition_clock >= 0) & (t - ignition_clock <= 5) & (peers >= 4) & (ex_lead > 0)
        previous_clock = self._diffusion_clock[prev] if t > session_start else np.zeros(n, dtype=np.int16)
        renewed = spreads & (started >= 2)
        first = np.where((self.sector_first[prev] < 0) & (ignition | renewed), t, self.sector_first[prev])
        self.sector_first[t] = first
        self.sector_peers[t] = np.where(eligible, peers, 0)
        window = max(session_start, t - 8)
        clock = np.where(renewed & ((previous_clock == 0) | (t - previous_clock >= 3)), t, previous_clock)
        self._diffusion_clock[t] = np.where(spreads, clock, 0)
        confirmed = spreads & (previous_clock > 0) & (clock > previous_clock) & (previous_clock >= window)
        previous_phase = self.sector_phase[prev] if t > session_start else 0
        self.sector_phase[t] = np.select(
            [confirmed, spreads & (previous_phase >= 2) & (previous_phase <= 3),
             ignition | (spreads & (first >= 0)), eligible & ~spreads & (previous_phase >= 2)],
            [2, 3, 1, 4],
        )
        s_st = self.stock_structure[t]
        structure_stk = np.where(np.isfinite(s_st), s_st, 0.0).astype(np.float32)
        active = np.isin(self.stock_tier[t], (1, 2, 3))
        if hasattr(model, 'sector_sum_batch'):
            S2 = model.sector_sum_batch(np.column_stack((structure_stk, active.astype(np.float32))))
            collective = S2[:, 0] / np.maximum(fresh_n, 1)
            available = S2[:, 1] / np.maximum(fresh_n, 1)
        elif hasattr(model, 'sector_sum'):
            collective = model.sector_sum(structure_stk[stock].astype(np.float64)) / np.maximum(fresh_n, 1)
            available = model.sector_sum(active[stock].astype(np.float64)) / np.maximum(fresh_n, 1)
        else:
            collective = np.bincount(sid, weights=structure_stk[stock], minlength=n) / np.maximum(fresh_n, 1)
            available = np.bincount(sid, weights=active[stock], minlength=n) / np.maximum(fresh_n, 1)
        act_timing = np.where(active[stock], self.stock_timing[t, stock], np.float32(0.0)).astype(np.float32, copy=False)
        if hasattr(model, 'sector_max'):
            leader = model.sector_max(act_timing, default=0.0)
        else:
            leader = np.zeros(n, dtype=np.float32)
            np.maximum.at(leader, sid, act_timing)
        structure = (
            0.47 * collective + 23 * _positive_score(ex_lead, max(0.7, relative_scale))
            + 18 * breadth + 12 * np.minimum(np.maximum(available / 0.4, 0.0), 1.0)
        )
        timing = (
            0.35 * leader + 23 * np.minimum(np.maximum(expansion / 0.25, 0.0), 1.0)
            + 21 * np.minimum(np.maximum(started / np.maximum(3, 0.15 * fresh_n), 0.0), 1.0)
            + 21 * np.minimum(np.maximum((9 - (t - np.maximum(clock, ignition_clock))) / 9, 0.0), 1.0)
            * ((spreads & (clock > 0)) | ignition)
        )
        self.sector_tier[t] = np.select(
            [eligible & (self.sector_phase[t] == 4), spreads & (expansion <= -0.12),
             confirmed, spreads & (self.sector_phase[t] == 3), spreads | ignition],
            [5, 4, 2, 3, 1],
        )
        self.sector_structure[t] = np.where(eligible, structure, np.nan)
        self.sector_timing[t] = np.where(eligible, timing, np.nan)
        self.sector_score[t] = np.where(eligible, 0.58 * structure + 0.42 * timing, np.nan)
        self._track_leaders(model, t, session_start, eligible, active)

    def _track_leaders(self, model, t, session_start, eligible, active):
        """已发现的同一波保留跟踪余量，只有更强的新证据才换人。"""
        stock, sid = model.stock_ids, model.sector_ids
        n = len(model.groups)
        ranks = self.stock_score[t] + _STOCK_RANK_ADJUST[self.stock_tier[t]]
        ranks = np.where(active & np.isfinite(ranks), ranks, np.float32(-np.inf)).astype(np.float32, copy=False)
        if hasattr(model, 'sector_max'):
            best = model.sector_max(ranks[stock], default=-np.inf)
        else:
            best = np.full(n, -np.inf, dtype=np.float32)
            np.maximum.at(best, sid, ranks[stock])
        leaders = np.full(n, len(ranks), dtype=np.int32)
        top = np.isfinite(best[sid]) & (ranks[stock] == best[sid])
        np.minimum.at(leaders, sid[top], stock[top])
        if t > session_start:
            prior = self.sector_lead[t - 1]
            prior_ranks = ranks[np.maximum(0, prior)]
            retain = (prior >= 0) & np.isfinite(prior_ranks) & (prior_ranks >= best - 10.0)
            leaders = np.where(retain, prior, leaders)
        self.sector_lead[t] = np.where(eligible & (leaders < len(ranks)), leaders, -1)

        available = np.flatnonzero(eligible & (self.sector_lead[t] >= 0) & (self.sector_tier[t] != 5))
        scores = self.sector_score[t, available] + _SECTOR_RANK_ADJUST[self.sector_tier[t, available]]
        if t > session_start:
            scores += 8 * self.sector_follow[t - 1, available]
        self.sector_follow[t] = False
        self.sector_follow[t, available[np.argsort(-scores, kind='stable')[:8]]] = True

    def snapshot(self):
        return {key: value.copy() for key, value in vars(self).items() if not key.startswith('_')}


def signals_at(frame, slot, code):
    """对应分钟内已出现的系统证据。"""
    start = frame.get('start')
    minutes = frame.get('minutes')
    if start is None or minutes is None:
        return ()
    cutoff = start + int(minutes[slot]) * 60 + 59
    entries = frame.get('signals', {}).get(code, ())
    i = bisect_right(entries, (cutoff, 99))
    # 使用真实墙钟，午休不会延长旧进场信号。融合观察不能盖过刚出现的台账保护。
    lower = bisect_right(entries, (cutoff - 300, 0), 0, i)
    return entries[lower:i]


def signal_at(frame, slot, code):
    return max((event for event in signals_at(frame, slot, code) if event[1] > 0),
               key=lambda event: (event[1], event[0]), default=None)


TIDE_CONFIRMED_LABEL = '盘口影子确认'
TIDE_CONFIRMED_KIND = 'V3_SHADOW_SHADOW_ENTRY'


def latest_shadow_signal(frame, slot, code):
    return max((event for event in signals_at(frame, slot, code) if event[2] == 'SHADOW'),
               key=lambda event: event[0], default=None)


def tide_voice_played_at(frame, slot, code):
    start = frame.get('start')
    minutes = frame.get('minutes')
    if start is None or minutes is None:
        return None
    cutoff = start + int(minutes[slot]) * 60 + 59
    entries = frame.get('signals', {}).get(code, ())
    end = bisect_right(entries, (cutoff, 99))
    window = entries[:end]
    voice_ts = next((event[0] for event in reversed(window) if event[2] == 'TIDE_VOICE'), None)
    if voice_ts is None:
        return None
    confirm_ts = next(
        (event[0] for event in reversed(window) if event[2] == 'SHADOW' and event[4] == TIDE_CONFIRMED_KIND),
        None,
    )
    if confirm_ts is not None and voice_ts < confirm_ts - 1.0:
        return None
    return voice_ts


def recent_launches(frame, slot):
    waves = frame.get('stock_wave')
    if waves is None:
        return np.zeros(len(frame['codes']), dtype=bool)
    minutes = frame['minutes']
    wave = waves[slot]
    age = minutes[slot] - minutes[np.maximum(wave, 0)]
    return (wave >= 0) & (age >= 0) & (age <= 5) & np.isin(frame['stock_phase'][slot], (1, 2, 3))


def discovery_rank(frame, prefix, slot, indices):
    scores = frame[f'{prefix}_score'][slot, indices]
    tiers = frame.get(f'{prefix}_tier')
    if tiers is None:
        return scores.copy()
    weights = _STOCK_RANK_ADJUST if prefix == 'stock' else _SECTOR_RANK_ADJUST
    rank = scores + weights[tiers[slot, indices]]
    if prefix == 'sector' and frame.get('sector_follow') is not None:
        rank += 8 * frame['sector_follow'][slot, indices]
    return rank


def _rank_candidates_at_slot(
    slot, size, codes, is_10pct_mask, scores, prices, relative, pct, bias, tiers, seen,
    structure, timing, momentum, anomaly, volume_ratio, market_valid,
    sector_score, sector_tier, sector_follow, stock_ids, sector_ids, has_sector_linkage,
    limit,
):
    started = ((seen[slot] >= 0) & (seen[slot] <= slot)) | (tiers[slot] == 4)
    bias_ok = (~np.isfinite(bias[slot])) | (bias[slot] >= 0)
    valid = (started & (tiers[slot] != 5) & np.isfinite(scores[slot])
             & np.isfinite(prices[slot]) & (prices[slot] > 0)
             & np.isfinite(relative[slot]) & (relative[slot] > 0)
             & np.isfinite(pct[slot]) & (pct[slot] > 0)
             & bias_ok)
    candidates = np.flatnonzero(valid) if market_valid is None or market_valid[slot] > 0 else np.empty(0, dtype=int)
    if not len(candidates):
        return candidates, candidates
    strength = relative[slot, candidates]
    change = pct[slot, candidates]
    structure_score = structure[slot, candidates] if structure is not None else scores[slot, candidates]
    timing_score = timing[slot, candidates] if timing is not None else scores[slot, candidates]
    rank = (0.34 * np.nan_to_num(structure_score) + 0.18 * np.nan_to_num(timing_score)
            + 18 * _positive_score(strength, 2.0) + 10 * _positive_score(change, 5.0))
    if is_10pct_mask is not None:
        is_lu_10 = is_10pct_mask[candidates] & (change >= 9.4) & np.isin(tiers[slot, candidates], (1, 2, 3))
        rank = rank + np.where(is_lu_10, 5.0, 0.0)
    elif codes is not None and len(codes) == size:
        cand_is_10 = np.array(
            [
                (lambda c: len(c) >= 6 and c.isdigit() and not c.startswith(('30', '68', '8', '4', '92')))(
                    str(codes[i]).strip().split('.')[0].zfill(6)
                )
                for i in candidates
            ],
            dtype=bool,
        )
        is_lu_10 = cand_is_10 & (change >= 9.4) & np.isin(tiers[slot, candidates], (1, 2, 3))
        rank = rank + np.where(is_lu_10, 5.0, 0.0)
    if anomaly is not None:
        rank += 0.12 * np.nan_to_num(anomaly[slot, candidates])
    if momentum is not None:
        rank += 6 * _positive_score(momentum[slot, candidates], 0.7)
    if volume_ratio is not None:
        ratio = volume_ratio[slot, candidates]
        # 缩量只给已确认承接/延续的收益。缺失采样量比没有加分。
        rank += 2 * (np.isin(tiers[slot, candidates], (2, 3)) & (ratio > 0) & (ratio < 0.8))
    if has_sector_linkage:
        # 板块跟随强度去弱留强：主线扩散/延续板块加权，孤立退潮脉冲惩罚（严格只读当前 slot）
        sec_base = np.nan_to_num(sector_score[slot], nan=0.0) + _SECTOR_RANK_ADJUST[sector_tier[slot]]
        if sector_follow is not None:
            sec_base = sec_base + 8.0 * sector_follow[slot]
        best_sec = np.full(size, -999.0, dtype=np.float32)
        np.maximum.at(best_sec, stock_ids, sec_base[sector_ids])
        cand_sec = best_sec[candidates]
        has_sec = cand_sec > -900.0
        strong_boost = np.where(has_sec & (cand_sec >= 45.0), np.clip((cand_sec - 40.0) * 0.22, 0.0, 14.0), 0.0)
        weak_penalty = np.where(has_sec & (cand_sec < 20.0), -10.0, 0.0)
        rank += strong_boost + weak_penalty
    ranked = candidates[np.argsort(-rank, kind='stable')[:limit]]
    return candidates, ranked


def stock_catch_rank_at_slot(frame, slot, limit=15):
    """O(1) 计算指定单个槽位的全市场个股捕手 Top N，避免主线程全天重算。"""
    codes = frame.get('codes') or ()
    size = len(codes)
    scores = frame.get('stock_score')
    prices = frame.get('prices')
    relative = frame.get('cum_strength')
    pct = frame.get('day_pct_stock')
    bias = frame.get('vwap_bias_stock')
    tiers = frame.get('stock_tier')
    seen = frame.get('stock_first')
    if size == 0 or any(matrix is None for matrix in (scores, prices, relative, pct, bias, tiers, seen)):
        return np.empty(0, dtype=int)
    latest = min(int(frame.get('latest', -1)), len(scores) - 1)
    s = int(slot)
    if s < 0 or s > latest:
        return np.empty(0, dtype=int)
    sector_score = frame.get('sector_score')
    sector_tier = frame.get('sector_tier')
    stock_ids = frame.get('stock_ids')
    sector_ids = frame.get('sector_ids')
    has_sector_linkage = (
        sector_score is not None
        and sector_tier is not None
        and stock_ids is not None
        and sector_ids is not None
        and len(stock_ids) > 0
        and len(sector_ids) == len(stock_ids)
    )
    _, ranked = _rank_candidates_at_slot(
        s, size, codes, None, scores, prices, relative, pct, bias, tiers, seen,
        frame.get('stock_structure'), frame.get('stock_timing'),
        frame.get('strength'), frame.get('stock_anomaly'),
        frame.get('stock_vol_ratio'), frame.get('market_valid'),
        sector_score, sector_tier, frame.get('sector_follow'),
        stock_ids, sector_ids, has_sector_linkage, limit,
    )
    return ranked


def stock_catch_timeline(frame, limit=10, *, prev_timeline=None, start_slot=0, checkpoint_out=None):
    """全市场个股观察席位。每个截面仅用自身及此前已确认的证据；支持严格因果增量追加。"""
    codes = frame.get('codes') or ()
    size = len(codes)
    scores = frame.get('stock_score')
    prices = frame.get('prices')
    relative = frame.get('cum_strength')
    pct = frame.get('day_pct_stock')
    bias = frame.get('vwap_bias_stock')
    tiers = frame.get('stock_tier')
    seen = frame.get('stock_first')
    if any(matrix is None for matrix in (scores, prices, relative, pct, bias, tiers, seen)):
        first = np.full(size, -1, dtype=np.int16)
        return (), first, first.copy()
    latest = min(int(frame.get('latest', -1)), len(scores) - 1)
    structure = frame.get('stock_structure')
    timing = frame.get('stock_timing')
    momentum = frame.get('strength')
    anomaly = frame.get('stock_anomaly')
    volume_ratio = frame.get('stock_vol_ratio')
    market_valid = frame.get('market_valid')
    sector_score = frame.get('sector_score')
    sector_tier = frame.get('sector_tier')
    sector_follow = frame.get('sector_follow')
    stock_ids = frame.get('stock_ids')
    sector_ids = frame.get('sector_ids')
    has_sector_linkage = (
        sector_score is not None
        and sector_tier is not None
        and stock_ids is not None
        and sector_ids is not None
        and len(stock_ids) > 0
        and len(sector_ids) == len(stock_ids)
    )
    is_10pct_mask = np.array(
        [
            (lambda c: len(c) >= 6 and c.isdigit() and not c.startswith(('30', '68', '8', '4', '92')))(
                str(c).strip().split('.')[0].zfill(6)
            )
            for c in codes
        ],
        dtype=bool,
    ) if len(codes) == size and size > 0 else None

    can_resume = (
        prev_timeline is not None
        and isinstance(prev_timeline, tuple)
        and len(prev_timeline) == 3
        and 0 <= int(start_slot) == len(prev_timeline[0]) <= latest + 1
        and (int(start_slot) > 0 or int(start_slot) == latest + 1)
        and len(prev_timeline[1]) == size
        and len(prev_timeline[2]) == size
    )
    if can_resume:
        prev_rankings, prev_first, prev_entered = prev_timeline
        if int(start_slot) == latest + 1:
            return prev_rankings, prev_first, prev_entered
        first = prev_first.copy()
        entered = prev_entered.copy()
        rankings = list(prev_rankings)
        begin_slot = int(start_slot)
    else:
        first = np.full(size, -1, dtype=np.int16)
        entered = first.copy()
        rankings = []
        begin_slot = 0

    for slot in range(begin_slot, latest + 1):
        if checkpoint_out is not None and slot == latest:
            checkpoint_out['slot'] = latest
            checkpoint_out['first'] = first.copy()
            checkpoint_out['entered'] = entered.copy()
        candidates, ranked = _rank_candidates_at_slot(
            slot, size, codes, is_10pct_mask, scores, prices, relative, pct, bias, tiers, seen,
            structure, timing, momentum, anomaly, volume_ratio, market_valid,
            sector_score, sector_tier, sector_follow, stock_ids, sector_ids, has_sector_linkage,
            limit,
        )
        if len(candidates):
            new = candidates[first[candidates] < 0]
            first[new] = slot
        if len(ranked):
            entered[ranked[entered[ranked] < 0]] = slot
        rankings.append(ranked)
    return tuple(rankings), first, entered


def industry_launch_candidates(frame, slot):
    """各行业独立保留近期起势席位，避免同市场的大热概念挤掉细分行业。"""
    early = recent_launches(frame, slot)
    if frame.get('stock_tier') is not None:
        early &= frame['stock_tier'][slot] == 1
    score = frame.get('stock_score')
    result = {}
    if score is None:
        return result
    for sid, (kind, members) in enumerate(zip(frame['sector_kinds'], frame['groups'])):
        if kind != 'industry':
            continue
        ids = members[early[members] & np.isfinite(score[slot, members])]
        if len(ids):
            capacity = min(18, max(4, int(np.sqrt(len(members))) + 5))
            ranked = discovery_rank(frame, 'stock', slot, ids)
            result[sid] = ids[np.argsort(-ranked, kind='stable')[:capacity]]
    return result


class TideSignalSource:
    """只读消费统一台账及现有融合流水，保留实际发现时间。"""

    def __init__(self):
        self.day, self.signature, self.cursor, self.spool = '', None, None, None
        self.paths, self.spool_paths = (), ()
        self.events = {}

    def _project(self, row):
        from ats.fusion.source_identity import is_replay_record, record_matches_day

        if is_replay_record(row) or not record_matches_day(row, self.day):
            return None
        fusion = row.get('fusion')
        if not isinstance(fusion, dict):
            return None
        veto = str(fusion.get('veto_reason') or '')
        tier = str(fusion.get('tier') or '0')
        if veto:
            event = 4, 'VETO', veto
        elif tier.isdecimal() and int(tier) >= 2 and not row.get('price_only'):
            tags = [str(row.get('lead_label') or '')]
            if row.get('open_low_vwap_confirmed') or fusion.get('open_low_vwap_confirmed'):
                tags.append('光脚VWAP主升')
            if row.get('d0_anomaly') or fusion.get('d0_anomaly'):
                tags.append('D0异动')
            detail = '·'.join(t for t in tags if t)
            event = 1, 'FUSION', detail
        else:
            return None
        return dict(ts=row.get('ts'), code=row.get('code'), source=row.get('source'), event=event)

    @staticmethod
    def _ledger_event(tier, source, kind):
        from ats.fusion.source_identity import is_replay_record

        if is_replay_record({'source': source}):
            return None
        if str(source).lower() == 'v3_strategy':
            tier = 'SHADOW'
        if source == 'tide_voice' and tier == 'VOICE_RECEIPT' and kind == 'SUCCESS':
            return 0, 'TIDE_VOICE', '已播报'
        return (SIGNAL_ORDER[tier], tier, str(kind or '')) if tier in SIGNAL_ORDER else None

    def _project_spool(self, row):
        from ats.fusion.source_identity import record_matches_day

        if not row.get('event_id') or not record_matches_day(row, self.day):
            return None
        event = self._ledger_event(row.get('priority_tier'), row.get('source'), row.get('signal_kind'))
        if event:
            return dict(event_id=row['event_id'], ts=row.get('ts'), code=row.get('code'),
                        source=row.get('source'), event=event)
        return None

    def read(self, root, day, last_second):
        from ats.fusion.shadow_io import DayLogCursor, day_paths, file_signature, log_directories, record_ts

        root = Path(root)
        paths = day_paths(log_directories(str(root / 'logs' / 'fusion_shadow')), day)
        ledger = root / 'logs' / 'signal_tracking' / 'unified_ledger.db'
        spool_paths = tuple(sorted((ledger.parent / 'spool').glob(f'spool_*_{day}.jsonl')))
        ledger_paths = [p for p in (ledger, ledger.with_name(ledger.name + '-wal')) if p.is_file()]
        signature = (day, file_signature([*paths, *spool_paths, *ledger_paths]))
        if signature == self.signature:
            return self.events
        if day != self.day or set(self.paths) - set(paths):
            self.cursor = DayLogCursor(compact=False, project=self._project)
        if day != self.day or set(self.spool_paths) - set(spool_paths):
            self.spool = DayLogCursor(compact=False, project=self._project_spool)
        self.day = day
        self.paths = tuple(paths)
        self.spool_paths = spool_paths
        self.cursor.refresh(paths)
        self.spool.refresh(spool_paths)
        start = last_second - 86400
        events = defaultdict(set)
        for row in self.cursor.rows() + self.spool.rows():
            ts = record_ts(row)
            if ts is None or not start <= ts < last_second:
                continue
            code = str(row.get('code') or '').split('.')[0].zfill(6)
            source = str(row.get('source') or '台账')
            rank, tier, detail = row['event']
            events[code].add((ts, rank, tier, source, detail))
        try:
            if ledger.is_file():
                with closing(sqlite3.connect(ledger.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.12)) as conn:
                    entries = conn.execute(
                        'SELECT ts, code, priority_tier, source, signal_kind FROM events '
                        'WHERE trade_date = ? AND ts >= ? AND ts < ?', (day, start, last_second),
                    )
                    for ts, code, tier, source, kind in entries:
                        event = self._ledger_event(tier, source, kind)
                        if event:
                            order, label, detail = event
                            events[str(code).split('.')[0].zfill(6)].add((ts, order, label, source or '台账', detail))
        except sqlite3.Error as exc:
            log.warning('潮汐台账读取失败 %s: %s', day, exc)
            signature = None
        self.signature = signature
        self.events = {key: tuple(sorted(values)) for key, values in events.items()}
        return self.events
