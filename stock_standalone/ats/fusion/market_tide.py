# -*- coding: utf-8 -*-
"""分钟级全局潮汐与多维资金地形底座，行情读取及计算均由单个后台任务持有。"""
from __future__ import annotations

import gzip
import json
import re
import time
import warnings
import zlib
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ats.fusion.replay import MINUTE_PUBLICATION_LAG, day_bounds, default_cache_path, load_minute_cache
from ats.fusion.tide_discovery import TideSignalSource, TideStructure
from sys_utils import get_app_root


MINUTES = np.r_[570:691, 780:901]
SPLIT = 121
WINDOW = 5
HOLD_AGE = 540  # 适配生产 3 分钟采样间隔(中位180s/p90=240s) + 发布滞后，同时满足10分钟过期边界
MAX_AGE = HOLD_AGE  # 向后兼容别名
EQUITY = re.compile(r'(?:00[0-3]|30[01]|60[0135]|68[89]|920)\d{3}$')

try:
    from ats.fusion.sector import ThemeMap as _ThemeMap
    _SECTOR_BROAD = set(getattr(_ThemeMap, 'BROAD', ()))
except Exception:
    _SECTOR_BROAD = set()

BROAD_CONCEPTS = frozenset(
    _SECTOR_BROAD
    | {
        '深股通',
        '沪股通',
        '国企改革',
        '央企国企改革',
        '地方国企改革',
        '融资融券',
        '转融券标的',
        'MSCI概念',
        '标普道琼斯A股',
        '富时罗素概念',
        '富时罗素概念股',
        '昨日涨停',
        '昨日连板',
        '昨日触板',
        '新股与次新股',
        '百元股',
        '高股息精选',
        '证金持股',
        '汇金持股',
    }
)


def minute_label(index: int) -> str:
    minute = int(MINUTES[int(index)])
    return f'{minute // 60:02d}:{minute % 60:02d}'


def _load_bidding_payload(root, day):
    files = sorted((Path(root) / 'snapshots').glob('bidding_[0-9]' + '[0-9]' * 7 + '.json.gz'))
    target = day.replace('-', '')
    for path in reversed(files):
        stamp = path.name[8:16]
        if stamp >= target:
            continue
        raw = path.read_bytes()
        data = json.loads(gzip.decompress(raw) if raw.startswith(b'\x1f\x8b') else zlib.decompress(raw))
        actual = str(data.get('data_date', '')).replace('-', '')
        if actual != stamp:
            continue
        return data, f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}'
    return None, ''


def read_members(root, day):
    # 只使用已经结束的交易日发布的成员名册。
    data, roster = _load_bidding_payload(root, day)
    if data is not None:
        meta = data.get('meta_cols') or {}
        rows = {}
        for code, name, category in zip(meta.get('code', ()), meta.get('n', ()), meta.get('c', ())):
            code = str(code).zfill(6)
            if EQUITY.fullmatch(code):
                rows[code] = (str(name or code), str(category or ''))
        if rows:
            return rows, roster
    raise ValueError(f'{day} 缺少此前交易日的板块名册')


def read_prev_anchors(root, day) -> Dict[str, Dict[str, float]]:
    """提取前一日收盘归档的昨收/昨高/昨低锚点（lc/lh/ll），缺失返回空字典。"""
    try:
        data, _ = _load_bidding_payload(root, day)
        if data is None:
            return {}
        meta = data.get('meta_cols') or {}
        codes = meta.get('code') or ()
        lcs = meta.get('lc') or ()
        lhs = meta.get('lh') or ()
        lls = meta.get('ll') or ()
        out: Dict[str, Dict[str, float]] = {}
        for idx, raw_code in enumerate(codes):
            code = str(raw_code).zfill(6)
            if not EQUITY.fullmatch(code):
                continue
            try:
                lc = float(lcs[idx]) if idx < len(lcs) and lcs[idx] is not None else 0.0
            except Exception:
                lc = 0.0
            try:
                lh = float(lhs[idx]) if idx < len(lhs) and lhs[idx] is not None else 0.0
            except Exception:
                lh = 0.0
            try:
                ll = float(lls[idx]) if idx < len(lls) and lls[idx] is not None else 0.0
            except Exception:
                ll = 0.0
            if lc > 0.0 or lh > 0.0 or ll > 0.0:
                out[code] = {'prev_close': lc, 'prev_high': lh, 'prev_low': ll}
        return out
    except Exception:
        return {}


def read_industry_map() -> Dict[str, str]:
    """安全获取只读二级行业映射（hangye），不可用时静默返回空字典。"""
    try:
        from ats.fusion.sector import get_sector_map

        smap = get_sector_map()
        if smap is not None and getattr(smap, 'ok', False):
            return dict(getattr(smap, 'code2sector', {}) or {})
    except Exception:
        pass
    return {}


class TideDay:
    def __init__(
        self,
        day,
        members,
        roster,
        industry_map: Optional[Dict[str, str]] = None,
        prev_anchors: Optional[Dict[str, Dict[str, float]]] = None,
    ):
        self.day, self.roster = day, roster
        self.start = day_bounds(day)[0]
        self.codes = tuple(sorted(members))
        self.index = pd.Index(self.codes)
        self.names = tuple(members[c][0] for c in self.codes)

        concept_groups: Dict[str, List[int]] = {}
        raw_concept_groups: Dict[str, List[int]] = {}
        industry_groups: Dict[str, List[int]] = {}
        ind_lookup = industry_map or {}

        for i, code in enumerate(self.codes):
            for tag in set(re.split('[;；]', members[code][1])):
                tag = tag.strip()
                if not tag or tag.lower() in ('nan', 'none') or tag == '0':
                    continue
                raw_concept_groups.setdefault(tag, []).append(i)
                if tag not in BROAD_CONCEPTS:
                    concept_groups.setdefault(tag, []).append(i)
            ind = str(ind_lookup.get(code) or '').strip()
            if ind and ind not in ('未分类', '0', '--', 'nan', 'None'):
                ind_name = ind if ind.startswith('[行业]') else f'[行业]{ind}'
                industry_groups.setdefault(ind_name, []).append(i)

        if not concept_groups and raw_concept_groups:
            concept_groups = raw_concept_groups

        sector_entries: List[Tuple[str, str, List[int]]] = []
        for name in sorted(industry_groups):
            sector_entries.append((name, 'industry', industry_groups[name]))
        for name in sorted(concept_groups):
            sector_entries.append((name, 'concept', concept_groups[name]))

        if not sector_entries:
            raise ValueError(f'{day} 名册没有可用板块')

        self.sectors = tuple(name for name, _kind, _ix in sector_entries)
        self.sector_kinds = tuple(kind for _name, kind, _ix in sector_entries)
        self.groups = tuple(np.array(ix, dtype=np.int32) for _name, _kind, ix in sector_entries)
        self.sizes = np.array([len(ix) for ix in self.groups])
        self.stock_ids = np.concatenate(self.groups)
        self.sector_ids = np.repeat(np.arange(len(self.groups)), self.sizes)
        self._non_empty_sec = np.flatnonzero(self.sizes > 0)
        self._sec_offsets = np.r_[0, np.cumsum(self.sizes[:-1])][self._non_empty_sec] if len(self._non_empty_sec) else np.array([], dtype=np.int64)

        shape = (len(MINUTES), len(self.codes))
        self.raw = np.full(shape, np.nan, dtype=np.float32)
        self.raw_low = np.full(shape, np.nan, dtype=np.float32)
        self.raw_vol = np.full(shape, np.nan, dtype=np.float32)
        self.raw_amt = np.full(shape, np.nan, dtype=np.float32)
        self.stamps = np.full(shape, -1, dtype=np.int32)
        self.completed_cache_stamps = np.full(shape, -1, dtype=np.int32)
        self.prev_close = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.prev_high = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.prev_low = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.vwap_3d = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.vwap_5d = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.first_price = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.day_open = np.full(len(self.codes), np.nan, dtype=np.float32)
        self._first_bar_low = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.prev_tail_vr = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.prev_avg_bar_vol = np.full(len(self.codes), np.nan, dtype=np.float32)
        self.prev_tail_shrink_ratio = np.full(len(self.groups), np.nan, dtype=np.float32)
        self._live_cum_vol = np.full(len(self.codes), np.nan, dtype=np.float64)
        self._live_cum_amt = np.full(len(self.codes), np.nan, dtype=np.float64)
        if prev_anchors:
            for i, code in enumerate(self.codes):
                anc = prev_anchors.get(code)
                if anc:
                    pc = float(anc.get('prev_close') or 0.0)
                    ph = float(anc.get('prev_high') or 0.0)
                    pl = float(anc.get('prev_low') or 0.0)
                    if pc > 0.0:
                        self.prev_close[i] = pc
                    if ph > 0.0:
                        self.prev_high[i] = ph
                    if pl > 0.0:
                        self.prev_low[i] = pl

        self.latest = -1
        self._calculated_through = -1
        self.last_quote = -1
        self.live_count = 0
        self.dirty = set()
        self.version = 0
        self.day_peak = 0.8
        self.cum_peak = 0.8
        self.flow_peak = 1.0
        self.vwap_peak = 1.5
        self.tide_peak = 2.0
        self.lift_peak = 1.5
        self.heat_smooth_peak = 0.8
        self._cached_snap_version = -1
        self._cached_heavy_mats: Optional[Dict[str, np.ndarray]] = None

        self.strength = np.full(shape, np.nan, dtype=np.float32)
        self.cum_strength = np.full(shape, np.nan, dtype=np.float32)
        self.day_pct_stock = np.full(shape, np.nan, dtype=np.float32)
        self.vwap_today = np.full(shape, np.nan, dtype=np.float32)
        self.vwap_bias_stock = np.full(shape, np.nan, dtype=np.float32)
        self.open_low_stock = np.zeros(shape, dtype=np.uint8)
        self.stock_vol_ratio = np.full(shape, np.nan, dtype=np.float32)
        self.stock_anomaly = np.full(shape, np.nan, dtype=np.float32)
        self.stock_anomaly_flags = np.zeros(shape, dtype=np.uint8)
        self.prices = self.raw.copy()
        self.volumes = np.full(shape, np.nan, dtype=np.float32)
        self.amounts = np.full(shape, np.nan, dtype=np.float32)

        small = (len(MINUTES), len(self.groups))
        self.heat = np.full(small, np.nan, dtype=np.float32)
        self.heat_smooth = np.full(small, np.nan, dtype=np.float32)
        self.cum_heat = np.full(small, np.nan, dtype=np.float32)
        self.day_pct = np.full(small, np.nan, dtype=np.float32)
        self.tide_level = np.full(small, np.nan, dtype=np.float32)
        self.vwap_bias = np.full(small, np.nan, dtype=np.float32)
        self.above_vwap_ratio = np.full(small, np.nan, dtype=np.float32)
        self.above_multi_vwap = np.full(small, np.nan, dtype=np.float32)
        self.open_low_ratio = np.full(small, np.nan, dtype=np.float32)
        self.sector_anomaly = np.full(small, np.nan, dtype=np.float32)
        self.lift = np.full(small, np.nan, dtype=np.float32)
        self.vol_ratio = np.full(small, np.nan, dtype=np.float32)
        self._sec_turn = np.full(small, np.nan, dtype=np.float32)
        self.breadth = np.full(small, np.nan, dtype=np.float32)
        self.accel = np.full(small, np.nan, dtype=np.float32)
        self.flow = np.full(small, np.nan, dtype=np.float32)
        self.sustain = np.zeros(small, dtype=np.int16)
        self.count = np.zeros(small, dtype=np.int32)
        self.market_valid = np.zeros(len(MINUTES), dtype=np.int32)
        self.market_up_ratio = np.full(len(MINUTES), np.nan, dtype=np.float32)
        self.structure = TideStructure(shape, small, self.codes)

    def insert(self, stock, seconds, prices, observed=None, volumes=None, amounts=None, lows=None, opens=None):
        # seconds 是可见时刻。严格拒收未来观察(seconds < observed)、超期报价(>HOLD_AGE)与跨午休拼窗。
        observed = seconds if observed is None else observed
        stock = np.asarray(stock, dtype=np.int64)
        seconds = np.asarray(seconds, dtype=np.int64)
        prices = np.asarray(prices, dtype=np.float64)
        observed = np.asarray(observed, dtype=np.int64)

        minutes = seconds // 60
        slots = np.searchsorted(MINUTES, minutes).clip(max=len(MINUTES) - 1)
        valid = (
            (stock >= 0)
            & (MINUTES[slots] == minutes)
            & np.isfinite(prices)
            & (prices > 0)
            & (seconds >= observed)
            & (seconds - observed <= HOLD_AGE)
            & ((minutes < 720) == (observed // 60 < 720))
        )
        slots, stock = slots[valid], stock[valid]
        obs, px = observed[valid], prices[valid]
        vol_arr = np.asarray(volumes, dtype=np.float64)[valid] if volumes is not None else None
        amt_arr = np.asarray(amounts, dtype=np.float64)[valid] if amounts is not None else None
        low_arr = np.asarray(lows, dtype=np.float64)[valid] if lows is not None else None
        open_arr = np.asarray(opens, dtype=np.float64)[valid] if opens is not None else None

        changed = obs > self.stamps[slots, stock]
        slots, stock, obs, px = slots[changed], stock[changed], obs[changed], px[changed]
        if not len(slots):
            return 0
        self.raw[slots, stock], self.stamps[slots, stock] = px, obs

        # 记录个股当日首笔有效价格作为缺昨收时的日内开盘基准兜底
        need_first = ~np.isfinite(self.first_price[stock])
        if need_first.any():
            for st_id, p_val in zip(stock[need_first], px[need_first]):
                if not np.isfinite(self.first_price[st_id]):
                    self.first_price[st_id] = float(p_val)

        if low_arr is not None:
            l_chg = low_arr[changed]
            l_ok = np.isfinite(l_chg) & (l_chg > 0.0)
            if l_ok.any():
                self.raw_low[slots[l_ok], stock[l_ok]] = l_chg[l_ok]

        if open_arr is not None:
            o_chg = open_arr[changed]
            o_ok = np.isfinite(o_chg) & (o_chg > 0.0) & (~np.isfinite(self.day_open[stock]))
            if o_ok.any():
                for st_id, o_val in zip(stock[o_ok], o_chg[o_ok]):
                    if not np.isfinite(self.day_open[st_id]):
                        self.day_open[st_id] = float(o_val)

        v_written = None
        if vol_arr is not None:
            v_chg = vol_arr[changed]
            v_ok = np.isfinite(v_chg) & (v_chg >= 0.0)
            if v_ok.any():
                self.raw_vol[slots[v_ok], stock[v_ok]] = v_chg[v_ok]
            v_written = np.where(v_ok, v_chg, np.nan)
        if amt_arr is not None:
            a_chg = amt_arr[changed]
            a_ok = np.isfinite(a_chg) & (a_chg >= 0.0)
            # 单价物理量纲守门员：防止手/股/金额单位错位（如688科创板实盘amount错位）直接污染VWAP
            if v_written is not None:
                both_pos = a_ok & np.isfinite(v_written) & (v_written > 0.0)
                if both_pos.any():
                    unit_px = np.divide(a_chg, np.maximum(v_written, 1e-9))
                    bad_unit = both_pos & ((unit_px < px * 0.70) | (unit_px > px * 1.30))
                    a_ok &= ~bad_unit
            if a_ok.any():
                self.raw_amt[slots[a_ok], stock[a_ok]] = a_chg[a_ok]

        self.latest = max(self.latest, int(slots.max()))
        self.last_quote = max(self.last_quote, int(obs.max()))
        self.dirty.update(np.unique(slots).tolist())
        return len(slots)

    def import_cache(self, cache):
        for i, code in enumerate(self.codes):
            arr = cache.get(code)
            if arr is None or len(arr) == 0:
                continue
            times = arr['time']
            a, b = np.searchsorted(times, (self.start, self.start + 86400))
            if a > 0:
                # 只要分钟缓存有严格早于当日 00:00 的记录，即以昨日最后一根有效收盘覆盖旧名册基准，避免跨多日失真
                pc = float(arr['close'][a - 1])
                if np.isfinite(pc) and pc > 0.0:
                    self.prev_close[i] = pc
                tail_a = max(0, a - 1200)
                day_ids = (times[tail_a:a].astype(np.int64) + 28800) // 86400
                uniq_d = np.unique(day_ids)
                if len(uniq_d):
                    sub_names = arr.dtype.names or ()
                    m1 = day_ids == uniq_d[-1]
                    if 'high' in sub_names and m1.any():
                        hv = float(np.nanmax(arr['high'][tail_a:a][m1]))
                        if np.isfinite(hv) and hv > 0.0:
                            self.prev_high[i] = hv
                    if 'low' in sub_names and m1.any():
                        lv = float(np.nanmin(arr['low'][tail_a:a][m1]))
                        if np.isfinite(lv) and lv > 0.0:
                            self.prev_low[i] = lv
                    if 'volume' in sub_names and m1.any():
                        p_day_start = int(uniq_d[-1]) * 86400 - 28800
                        p_secs = times[tail_a:a][m1].astype(np.int64) - p_day_start
                        v_p1 = arr['volume'][tail_a:a][m1].astype(np.float64)
                        tail_v = v_p1[p_secs >= 14 * 3600 + 30 * 60]
                        pos_v = v_p1[np.isfinite(v_p1) & (v_p1 > 0.0)]
                        if len(pos_v):
                            pv_m = float(np.nanmedian(pos_v))
                            pa_m = float(np.nanmean(pos_v))
                            if np.isfinite(pa_m) and pa_m > 0.0:
                                self.prev_avg_bar_vol[i] = pa_m
                            if len(tail_v) and np.isfinite(pv_m) and pv_m > 0.0:
                                tv_m = float(np.nanmean(tail_v))
                                if np.isfinite(tv_m):
                                    self.prev_tail_vr[i] = float(np.clip(tv_m / pv_m, 0.0, 5.0))
                    c_tail = arr['close'][tail_a:a].astype(np.float64)
                    v_tail = np.maximum(arr['volume'][tail_a:a].astype(np.float64), 0.0) if 'volume' in sub_names else None
                    for k_days, target_arr in ((3, self.vwap_3d), (5, self.vwap_5d)):
                        mk = np.isin(day_ids, uniq_d[-k_days:])
                        if mk.any():
                            if v_tail is not None:
                                sv = float(v_tail[mk].sum())
                                if sv > 0.0:
                                    target_arr[i] = float((c_tail[mk] * v_tail[mk]).sum() / sv)
                                    continue
                            target_arr[i] = float(np.nanmean(c_tail[mk]))
            if b - a < 2:
                continue
            secs = times[a:b].astype(np.int64) - self.start
            names = arr.dtype.names or ()
            if secs[0] <= 9 * 3600 + 40 * 60:
                o0 = float(arr['open'][a]) if 'open' in names else float(arr['close'][a])
                if np.isfinite(o0) and o0 > 0.0 and not np.isfinite(self.day_open[i]):
                    self.day_open[i] = o0
                if secs[0] <= 9 * 3600 + 31 * 60:
                    l0 = float(arr['low'][a]) if 'low' in names else float(arr['close'][a])
                    if np.isfinite(l0) and l0 > 0.0:
                        self._first_bar_low[i] = l0
            lows = arr['low'][a:b - 1].astype(np.float64) if 'low' in names else None
            vols = arr['volume'][a:b - 1].astype(np.float64) if 'volume' in names else None
            amts = None
            amt_field = 'amount_yuan' if 'amount_yuan' in names else ('amount' if 'amount' in names else None)
            if amt_field:
                raw_amts = arr[amt_field][a:b - 1].astype(np.float64)
                valid_amt = np.isfinite(raw_amts) & (raw_amts >= 0.0)
                if amt_field == 'amount' and vols is not None and 'low' in names and 'high' in names:
                    lows_chk = arr['low'][a:b - 1].astype(np.float64)
                    highs = arr['high'][a:b - 1].astype(np.float64)
                    unit_px = np.divide(raw_amts, np.maximum(vols, 1e-9))
                    valid_amt &= ((vols == 0.0) & (raw_amts == 0.0)) | (
                        (vols > 0.0) & (unit_px >= lows_chk * 0.95) & (unit_px <= highs * 1.05)
                    )
                amts = np.where(valid_amt, raw_amts, np.nan)
            # 同一交易日后续采样才确认上一根；不在午后重放早盘尾笔。
            available = secs[1:] + MINUTE_PUBLICATION_LAG
            observed = secs[:-1] + 59
            self.insert(
                np.full(b - a - 1, i),
                available,
                arr['close'][a:b - 1],
                observed,
                volumes=vols,
                amounts=amts,
                lows=lows,
            )
            if lows is not None:
                slots = np.searchsorted(MINUTES, available // 60).clip(max=len(MINUTES) - 1)
                accepted = (MINUTES[slots] == available // 60) & (self.stamps[slots, i] == observed)
                self.completed_cache_stamps[slots[accepted], i] = observed[accepted]

    def import_frame(self, frame, now):
        if frame is None or frame.empty or 'ticktime' not in frame:
            return 0
        col = next((c for c in ('trade', 'close', 'price') if c in frame), None)
        if not col:
            return 0
        ticks = frame['ticktime']
        if pd.api.types.is_numeric_dtype(ticks):
            nums = pd.to_numeric(ticks, errors='coerce')
            seconds = nums.where(nums < 1e12, nums / 1000) - self.start
        else:
            text = ticks.astype(str).str.strip()
            clock_only = text.str.fullmatch(r'\d{2}:\d{2}:\d{2}(?:\.\d+)?')
            if clock_only.any():
                dates = frame.get('trade_date', frame.attrs.get('trade_date', ''))
                if isinstance(dates, pd.Series):
                    text = text.mask(clock_only, dates.astype(str).str[:10] + ' ' + text)
                else:
                    text = text.mask(clock_only, str(dates)[:10] + ' ' + text if dates else '')
            parsed = pd.to_datetime(text, errors='coerce')
            if isinstance(parsed.dtype, pd.DatetimeTZDtype):
                parsed = parsed.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None)
            seconds = (parsed - pd.Timestamp(self.day)).dt.total_seconds()
        secs = seconds.fillna(-1).to_numpy(dtype=np.int64)
        good = (secs >= 0) & (secs < 86400) & (secs + self.start <= now)
        if not good.any():
            return 0
        indices = self.index.get_indexer(frame.index.astype(str))
        px = pd.to_numeric(frame[col], errors='coerce').to_numpy()
        # 若实时表带昨收列(last_close / lastp1d / pre_close)，补齐尚缺的 prev_close
        lc_col = next((c for c in ('last_close', 'lastp1d', 'llastp', 'pre_close') if c in frame), None)
        if lc_col:
            lcs = pd.to_numeric(frame[lc_col], errors='coerce').to_numpy()
            valid_idx = indices[good]
            valid_lc = lcs[good]
            ok_lc = (valid_idx >= 0) & np.isfinite(valid_lc) & (valid_lc > 0.0)
            if ok_lc.any():
                for ii, lcv in zip(valid_idx[ok_lc], valid_lc[ok_lc]):
                    if not np.isfinite(self.prev_close[ii]):
                        self.prev_close[ii] = float(lcv)

        good_idx = indices[good]
        good_secs = secs[good]
        good_px = px[good]
        if 'open' in frame:
            opens = pd.to_numeric(frame['open'], errors='coerce').to_numpy()[good]
            ok_o = (good_idx >= 0) & np.isfinite(opens) & (opens > 0.0)
            if ok_o.any():
                for ii, ov in zip(good_idx[ok_o], opens[ok_o]):
                    if not np.isfinite(self.day_open[ii]):
                        self.day_open[ii] = float(ov)
        good_lows = pd.to_numeric(frame['low'], errors='coerce').to_numpy(dtype=np.float64)[good] if 'low' in frame else None
        vol_col = next((c for c in ('volume', 'vol') if c in frame), None)
        d_vols = None
        if vol_col:
            raw_v = pd.to_numeric(frame[vol_col], errors='coerce').to_numpy(dtype=np.float64)[good]
            d_vols = np.full(len(good_idx), np.nan, dtype=np.float64)
            # 实时快照量均为当日全天累计值：只取严格递增的两次快照差分作为本分钟增量，首次见基线只记录不写入单分钟槽
            good_slots = np.searchsorted(MINUTES, good_secs // 60).clip(max=len(MINUTES) - 1)
            for k_i, (stk_i, sl_i, v_cum) in enumerate(zip(good_idx.tolist(), good_slots.tolist(), raw_v.tolist())):
                if stk_i < 0 or not np.isfinite(v_cum) or v_cum < 0.0:
                    continue
                prev_cum = self._live_cum_vol[stk_i]
                if not np.isfinite(prev_cum) or v_cum < prev_cum:
                    self._live_cum_vol[stk_i] = v_cum
                elif v_cum > prev_cum:
                    delta_v = v_cum - prev_cum
                    self._live_cum_vol[stk_i] = v_cum
                    # 若当前分钟槽尚无分钟缓存写入的量，才补充实时差分增量
                    if not (np.isfinite(self.raw_vol[sl_i, stk_i]) and self.raw_vol[sl_i, stk_i] > 0.0):
                        d_vols[k_i] = delta_v

        d_amts = None
        if 'amount' in frame:
            raw_a = pd.to_numeric(frame['amount'], errors='coerce').to_numpy(dtype=np.float64)[good]
            d_amts = np.full(len(good_idx), np.nan, dtype=np.float64)
            good_slots = np.searchsorted(MINUTES, good_secs // 60).clip(max=len(MINUTES) - 1)
            for k_i, (stk_i, sl_i, a_cum) in enumerate(zip(good_idx.tolist(), good_slots.tolist(), raw_a.tolist())):
                if stk_i < 0 or not np.isfinite(a_cum) or a_cum < 0.0:
                    continue
                prev_a = self._live_cum_amt[stk_i]
                if not np.isfinite(prev_a) or a_cum < prev_a:
                    self._live_cum_amt[stk_i] = a_cum
                elif a_cum > prev_a:
                    delta_a = a_cum - prev_a
                    self._live_cum_amt[stk_i] = a_cum
                    if not (np.isfinite(self.raw_amt[sl_i, stk_i]) and self.raw_amt[sl_i, stk_i] > 0.0):
                        d_amts[k_i] = delta_a

        added = self.insert(good_idx, good_secs, good_px, volumes=d_vols, amounts=d_amts, lows=good_lows)
        self.live_count += added
        return added

    def _asof(self, slot: int, max_age_sec: int = HOLD_AGE) -> Tuple[np.ndarray, np.ndarray]:
        begin = max(0 if slot < SPLIT else SPLIT, slot - max_age_sec // 60)
        stamps = self.stamps[begin:slot + 1]
        indices = stamps.argmax(axis=0)
        cols = np.arange(len(self.codes))
        seen = stamps[indices, cols]
        prices = self.raw[begin + indices, cols]
        ok = (MINUTES[slot] * 60 + 59 - seen <= max_age_sec) & (seen >= 0)
        # 午后开盘初段：若尚无午后新报价，在 3m 采样首波到达前的过渡窗内无缝承接上午收盘价
        if slot >= SPLIT and (~ok).any():
            am_rem = min(max_age_sec, max_age_sec + 180 - (slot - SPLIT) * 60)
            if am_rem >= 0:
                am_beg = max(0, SPLIT - 1 - am_rem // 60)
                st_am = self.stamps[am_beg:SPLIT]
                if len(st_am):
                    idx_am = st_am.argmax(axis=0)
                    seen_am = st_am[idx_am, cols]
                    ok_am = (seen_am >= 0) & (MINUTES[SPLIT - 1] * 60 + 59 - seen_am <= am_rem)
                    use_am = (~ok) & ok_am
                    if use_am.any():
                        prices = np.where(use_am, self.raw[am_beg + idx_am, cols], prices)
                        seen = np.where(use_am, seen_am, seen)
                        ok = ok | use_am
        return np.where(ok, prices, np.nan), seen

    def _asof_with_vol_amt(self, slot: int, max_age_sec: int = HOLD_AGE) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        begin = max(0 if slot < SPLIT else SPLIT, slot - max_age_sec // 60)
        stamps = self.stamps[begin:slot + 1]
        indices = stamps.argmax(axis=0)
        cols = np.arange(len(self.codes))
        seen = stamps[indices, cols]
        rows_idx = begin + indices
        prices = self.raw[rows_idx, cols]
        vols = self.raw_vol[rows_idx, cols]
        amts = self.raw_amt[rows_idx, cols]
        ok = (MINUTES[slot] * 60 + 59 - seen <= max_age_sec) & (seen >= 0)
        if slot >= SPLIT and (~ok).any():
            am_rem = min(max_age_sec, max_age_sec + 180 - (slot - SPLIT) * 60)
            if am_rem >= 0:
                am_beg = max(0, SPLIT - 1 - am_rem // 60)
                st_am = self.stamps[am_beg:SPLIT]
                if len(st_am):
                    idx_am = st_am.argmax(axis=0)
                    seen_am = st_am[idx_am, cols]
                    rows_am = am_beg + idx_am
                    ok_am = (seen_am >= 0) & (MINUTES[SPLIT - 1] * 60 + 59 - seen_am <= am_rem)
                    use_am = (~ok) & ok_am
                    if use_am.any():
                        prices = np.where(use_am, self.raw[rows_am, cols], prices)
                        vols = np.where(use_am, self.raw_vol[rows_am, cols], vols)
                        amts = np.where(use_am, self.raw_amt[rows_am, cols], amts)
                        seen = np.where(use_am, seen_am, seen)
                        ok = ok | use_am
        return (
            np.where(ok, prices, np.nan),
            seen,
            np.where(ok, vols, np.nan),
            np.where(ok, amts, np.nan),
        )

    def sector_max(self, stock_mapped_values: np.ndarray, default: float = -np.inf) -> np.ndarray:
        """按预分组连续切片执行 C 级 reduceat 最大值归约，替代高开销的 np.maximum.at。"""
        out = np.full(len(self.groups), default, dtype=np.float32)
        if len(self._non_empty_sec):
            out[self._non_empty_sec] = np.maximum.reduceat(stock_mapped_values, self._sec_offsets)
        return out

    def _min_market_coverage(self) -> int:
        n_total = len(self.codes)
        if n_total < 30:
            return max(3, int(np.ceil(n_total * 0.5)))
        return max(30, int(n_total * 0.15))

    def _clear_slot_outputs(self, slot: int, valid_cnt: int = 0) -> None:
        self.strength[slot] = np.nan
        self.cum_strength[slot] = np.nan
        self.day_pct_stock[slot] = np.nan
        self.vwap_bias_stock[slot] = np.nan
        self.open_low_stock[slot] = 0
        self.stock_vol_ratio[slot] = np.nan
        self.stock_anomaly[slot] = np.nan
        self.stock_anomaly_flags[slot] = 0
        self.volumes[slot] = np.nan
        self.amounts[slot] = np.nan
        self.heat[slot] = np.nan
        self.heat_smooth[slot] = np.nan
        self.cum_heat[slot] = np.nan
        self.day_pct[slot] = np.nan
        self.tide_level[slot] = np.nan
        self.vwap_bias[slot] = np.nan
        self.above_vwap_ratio[slot] = np.nan
        self.above_multi_vwap[slot] = np.nan
        self.open_low_ratio[slot] = np.nan
        self.sector_anomaly[slot] = np.nan
        self.lift[slot] = np.nan
        self.vol_ratio[slot] = np.nan
        self._sec_turn[slot] = np.nan
        self.breadth[slot] = np.nan
        self.accel[slot] = np.nan
        self.flow[slot] = np.nan
        self.sustain[slot] = 0
        self.count[slot] = 0
        self.market_valid[slot] = int(valid_cnt)
        self.market_up_ratio[slot] = np.nan

    def calculate(self):
        if not self.dirty:
            return False
        # 扩散刷新区间覆盖前向持有期与趋势持续滚动传播
        max_expand = WINDOW + HOLD_AGE // 60 + 2
        slots_set = {
            t
            for s in self.dirty
            for t in range(s, min(self.latest + 1, s + max_expand))
        }
        # 新报价跳过若干分钟时也补齐中间 as-of 槽，时间结构从上次状态连续推进。
        slots_set.update(range(self._calculated_through + 1, self.latest + 1))
        # 若持续天数/增速需向下游传递，则从最小脏槽延伸到对应半日末尾
        if slots_set:
            min_s = min(slots_set)
            if min_s < SPLIT and self.latest >= 0:
                slots_set.update(range(min_s, min(SPLIT, self.latest + 1)))
            if self.latest >= SPLIT:
                slots_set.update(range(max(SPLIT, min_s), self.latest + 1))
        slots = sorted(slots_set)

        min_market = self._min_market_coverage()
        ref_base = np.where(
            np.isfinite(self.prev_close) & (self.prev_close > 0.0),
            self.prev_close,
            self.first_price,
        )
        # 多日水平尺锚：优先 max(3V, 5V)，缺失则退回 prev_close
        with np.errstate(all='ignore'):
            has_3v = np.isfinite(self.vwap_3d) & (self.vwap_3d > 0.0)
            has_5v = np.isfinite(self.vwap_5d) & (self.vwap_5d > 0.0)
            multi_anchor = np.where(
                has_3v & has_5v,
                np.maximum(self.vwap_3d, self.vwap_5d),
                np.where(has_3v, self.vwap_3d, np.where(has_5v, self.vwap_5d, ref_base)),
            )

        # 基于截至 self.latest 的真实 bar 成交量/额做因果累计 VWAP（未收到新 bar 的槽为 0 避免重复累加）
        if self.latest >= 0:
            s_end = self.latest + 1
            raw_p_sl = self.raw[:s_end]
            raw_v_sl = self.raw_vol[:s_end]
            raw_a_sl = self.raw_amt[:s_end]
            p_ok_sl = np.isfinite(raw_p_sl) & (raw_p_sl > 0.0)
            v_ok_sl = p_ok_sl & np.isfinite(raw_v_sl) & (raw_v_sl > 0.0)
            a_ok_sl = p_ok_sl & np.isfinite(raw_a_sl) & (raw_a_sl > 0.0)

            v_bar = np.where(v_ok_sl, raw_v_sl, 0.0).astype(np.float64)
            a_bar = np.where(a_ok_sl, raw_a_sl, np.where(v_ok_sl, raw_v_sl * raw_p_sl, 0.0)).astype(np.float64)
            cum_v = np.cumsum(v_bar, axis=0)
            cum_v_bars = np.cumsum(v_ok_sl.astype(np.float64), axis=0)
            cum_a = np.cumsum(a_bar, axis=0)

            cum_p = np.cumsum(np.where(p_ok_sl, raw_p_sl, 0.0).astype(np.float64), axis=0)
            cum_c = np.cumsum(p_ok_sl.astype(np.float64), axis=0)
            with np.errstate(divide='ignore', invalid='ignore'):
                twap_sl = np.where(cum_c > 0.0, cum_p / np.maximum(cum_c, 1.0), np.nan)
                vwap_sl = np.where(cum_v > 0.0, cum_a / np.maximum(cum_v, 1e-9), twap_sl)
                # 数学物理铁闸：正权重成交均价必在当日截至 t 的 [最低价, 最高价] 区间内，超界立即安全退回 twap_sl
                run_low = np.minimum.accumulate(np.where(p_ok_sl, raw_p_sl.astype(np.float64), np.inf), axis=0)
                run_high = np.maximum.accumulate(np.where(p_ok_sl, raw_p_sl.astype(np.float64), -np.inf), axis=0)
                has_bounds = np.isfinite(run_low) & np.isfinite(run_high) & (run_low > 0.0)
                bad_vwap = has_bounds & np.isfinite(vwap_sl) & ((vwap_sl < run_low * 0.99) | (vwap_sl > run_high * 1.01))
                vwap_sl = np.where(bad_vwap, twap_sl, vwap_sl)
            self.vwap_today[:s_end] = vwap_sl.astype(np.float32)

        n_sec = len(self.groups)
        n_stk = len(self.codes)
        run_low_ohlc = None
        if self.latest >= 0:
            eff_low_sl = np.where(
                np.isfinite(self.raw_low[:s_end]) & (self.raw_low[:s_end] > 0.0),
                self.raw_low[:s_end].astype(np.float64),
                np.where(p_ok_sl, raw_p_sl.astype(np.float64), np.inf),
            )
            run_low_ohlc = np.minimum.accumulate(np.where(eff_low_sl > 0.0, eff_low_sl, np.inf), axis=0)
            if np.isfinite(self._first_bar_low).any():
                fb_l = np.where(
                    np.isfinite(self._first_bar_low) & (self._first_bar_low > 0.0),
                    self._first_bar_low.astype(np.float64),
                    np.inf,
                )
                run_low_ohlc = np.minimum(run_low_ohlc, fb_l[None, :])
            pt_vals = self.prev_tail_vr[self.stock_ids]
            pt_m = np.isfinite(pt_vals) & (pt_vals >= 0.0)
            if pt_m.any():
                pt_ids = self.sector_ids[pt_m]
                pt_n = np.bincount(pt_ids, minlength=n_sec)
                pt_shr = np.bincount(pt_ids, weights=(pt_vals[pt_m] <= 0.85), minlength=n_sec)
                self.prev_tail_shrink_ratio = np.where(
                    pt_n >= 4, 100.0 * pt_shr / np.maximum(pt_n, 1), np.nan
                ).astype(np.float32)

        for t in slots:
            p, seen, v_asof, a_asof = self._asof_with_vol_amt(t)
            self.prices[t] = p
            self.volumes[t] = v_asof
            self.amounts[t] = a_asof
            if t < WINDOW:
                self._clear_slot_outputs(t, 0)
                continue

            base, prev = self._asof(t - WINDOW)
            # 对 3 分钟采样间隙(seen == prev)允许向前再找 1~3 分钟基准（午后初段自然跨午休对接 11:25 前后）
            same_mask = (seen <= prev) & np.isfinite(p) & (t - WINDOW - 3 >= 0)
            if same_mask.any():
                base_fb, prev_fb = self._asof(max(0, t - WINDOW - 3))
                use_fb = same_mask & (seen > prev_fb) & np.isfinite(base_fb) & (base_fb > 0)
                base = np.where(use_fb, base_fb, base)
                prev = np.where(use_fb, prev_fb, prev)

            change = np.where(
                (seen > prev) & np.isfinite(p) & np.isfinite(base) & (base > 0),
                (p / base - 1.0) * 100.0,
                np.nan,
            )
            valid = np.isfinite(change)
            valid_cnt = int(valid.sum())

            # 当日累计相对强度与个股当日涨幅（完全不依赖 5m 窗口采样对齐）
            day_chg = np.where(
                np.isfinite(p) & np.isfinite(ref_base) & (ref_base > 0.0),
                (p / ref_base - 1.0) * 100.0,
                np.nan,
            )
            day_valid = np.isfinite(day_chg)
            day_valid_cnt = int(day_valid.sum())

            if day_valid_cnt < min_market and valid_cnt < min_market:
                self._clear_slot_outputs(t, max(valid_cnt, day_valid_cnt))
                self.structure.update(self, t, SPLIT if t >= SPLIT else 0, seen, MINUTES[t] * 60 + 59)
                continue

            # 若短窗 5m 样本达标则计算 5m 相对超额；否则使用有效集合
            if valid_cnt >= min_market:
                relative = change - change[valid].mean(dtype=np.float64)
            else:
                relative = np.full(n_stk, np.nan, dtype=np.float64)
            self.strength[t] = relative

            if day_valid_cnt >= min_market:
                cum_rel = day_chg - day_chg[day_valid].mean(dtype=np.float64)
                self.day_pct_stock[t] = day_chg
                self.cum_strength[t] = cum_rel
                self.market_up_ratio[t] = float((day_chg[day_valid] > 0.0).mean() * 100.0)
            else:
                cum_rel = np.full(n_stk, np.nan, dtype=np.float64)
                self.day_pct_stock[t] = np.nan
                self.cum_strength[t] = np.nan
                self.market_up_ratio[t] = np.nan

            self.market_valid[t] = max(valid_cnt, day_valid_cnt)

            # 个股 VWAP 水平尺偏离% 与站上多日水平尺判定
            vwap_t = self.vwap_today[t]
            vb_stock = np.where(
                np.isfinite(p) & np.isfinite(vwap_t) & (vwap_t > 0.0),
                (p / vwap_t - 1.0) * 100.0,
                np.nan,
            )
            self.vwap_bias_stock[t] = vb_stock
            above_multi_stk = np.where(
                np.isfinite(p) & np.isfinite(multi_anchor) & (multi_anchor > 0.0),
                (p >= multi_anchor).astype(np.float64),
                np.nan,
            )

            # 板块级聚合：优先基于更连续的 day_valid 口径计算成员覆盖与上涨家数
            use_chg = day_chg if day_valid_cnt >= min_market else cum_rel
            use_rel = cum_rel

            vals_rel = use_rel[self.stock_ids]
            mask_c = np.isfinite(vals_rel)
            ids_c = self.sector_ids[mask_c]
            n = np.bincount(ids_c, minlength=n_sec)
            eligible = (n >= 8) & (n >= self.sizes * 0.7)

            # 1) 5m 脉冲超额 (heat 保持兼容，heat_smooth 做半日因果 EMA 供 3D 展示)
            vals_5m = relative[self.stock_ids]
            mask_5m = np.isfinite(vals_5m)
            ids_5m = self.sector_ids[mask_5m]
            n_5m = np.bincount(ids_5m, minlength=n_sec)
            sums_5m = np.bincount(ids_5m, weights=vals_5m[mask_5m], minlength=n_sec)
            elig_5m = (n_5m >= 8) & (n_5m >= self.sizes * 0.7)
            heat_now = np.where(elig_5m, sums_5m / np.maximum(n_5m, 1), np.nan)
            self.heat[t] = heat_now
            if t > WINDOW:
                prev_hs = self.heat_smooth[t - 1]
                self.heat_smooth[t] = np.where(
                    np.isfinite(heat_now) & np.isfinite(prev_hs),
                    0.45 * heat_now + 0.55 * prev_hs,
                    heat_now,
                )
            else:
                self.heat_smooth[t] = heat_now

            # 2) 当日累计超额 (cum_heat)、当日平均涨幅 (day_pct)、海平面连续潮汐 (tide_level) 与上涨家数比
            sums_cum = np.bincount(ids_c, weights=vals_rel[mask_c], minlength=n_sec)
            sums_day = np.bincount(ids_c, weights=use_chg[self.stock_ids[mask_c]], minlength=n_sec)
            up_cnt = np.bincount(ids_c, weights=(use_chg[self.stock_ids[mask_c]] > 0.0), minlength=n_sec)

            self.cum_heat[t] = np.where(eligible, sums_cum / np.maximum(n, 1), np.nan)
            day_now = np.where(eligible, sums_day / np.maximum(n, 1), np.nan)
            self.day_pct[t] = day_now
            self.breadth[t] = np.where(eligible, 100.0 * up_cnt / np.maximum(n, 1), np.nan)
            self.count[t] = n

            if t > WINDOW:
                prev_tl = self.tide_level[t - 1]
                self.tide_level[t] = np.where(
                    eligible & np.isfinite(day_now) & np.isfinite(prev_tl),
                    0.28 * day_now + 0.72 * prev_tl,
                    day_now,
                )
            else:
                self.tide_level[t] = day_now

            # 2.1) VWAP 水平尺偏离、水尺上方占比、多日水平尺突破占比
            vb_vals = vb_stock[self.stock_ids]
            vb_mask = np.isfinite(vb_vals)
            vb_ids = self.sector_ids[vb_mask]
            vb_n = np.bincount(vb_ids, minlength=n_sec)
            vb_sum = np.bincount(vb_ids, weights=vb_vals[vb_mask], minlength=n_sec)
            vb_abv = np.bincount(vb_ids, weights=(vb_vals[vb_mask] > 0.0), minlength=n_sec)
            self.vwap_bias[t] = np.where(eligible & (vb_n >= 4), vb_sum / np.maximum(vb_n, 1), np.nan)
            self.above_vwap_ratio[t] = np.where(eligible & (vb_n >= 4), 100.0 * vb_abv / np.maximum(vb_n, 1), np.nan)

            am_vals = above_multi_stk[self.stock_ids]
            am_mask = np.isfinite(am_vals)
            am_ids = self.sector_ids[am_mask]
            am_n = np.bincount(am_ids, minlength=n_sec)
            am_sum = np.bincount(am_ids, weights=am_vals[am_mask], minlength=n_sec)
            self.above_multi_vwap[t] = np.where(eligible & (am_n >= 4), 100.0 * am_sum / np.maximum(am_n, 1), np.nan)

            # 2.1b) 严格因果 Open≈Low 守低特征与高开高走识别
            d_open = np.where(np.isfinite(self.day_open) & (self.day_open > 0.0), self.day_open, self.first_price)
            rl_t = run_low_ohlc[t] if run_low_ohlc is not None else p
            tol = np.maximum(0.015, d_open * 0.0018)
            is_ol = (
                np.isfinite(p)
                & np.isfinite(d_open) & (d_open > 0.0)
                & np.isfinite(rl_t) & np.isfinite(ref_base) & (ref_base > 0.0)
                & ((d_open - rl_t) <= tol)
                & (p >= d_open * 0.999)
                & (p > ref_base)
            )
            is_gap_run = (
                np.isfinite(p)
                & np.isfinite(d_open) & np.isfinite(ref_base) & (ref_base > 0.0)
                & (d_open >= ref_base * 1.004)
                & (p >= d_open * 1.008)
                & np.isfinite(rl_t) & (rl_t >= ref_base * 0.998)
            )
            self.open_low_stock[t] = (is_ol.astype(np.uint8) | (is_gap_run.astype(np.uint8) << 1))
            ol_vals = is_ol[self.stock_ids]
            ol_cnt = np.bincount(ids_c, weights=ol_vals[mask_c].astype(np.float64), minlength=n_sec)
            self.open_low_ratio[t] = np.where(eligible, 100.0 * ol_cnt / np.maximum(n, 1), np.nan)

            # 2.2) 谷底弹升跨度 lift (严格因果只看 0..t)
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', RuntimeWarning)
                rmin = np.nanmin(self.day_pct[:t + 1], axis=0)
            self.lift[t] = np.where(
                eligible & np.isfinite(day_now) & np.isfinite(rmin),
                np.maximum(0.0, day_now - rmin),
                np.nan,
            )

            # 3) 真实分钟成交额与缩量/放量比 vol_ratio（按当槽实际采样到 bar 的活跃成员均额，消除 3 分钟错峰采样毛刺）
            raw_p_t = self.raw[t]
            raw_v_t = self.raw_vol[t]
            raw_a_t = self.raw_amt[t]
            bar_turn = np.where(
                np.isfinite(raw_a_t) & (raw_a_t > 0.0),
                raw_a_t,
                np.where(np.isfinite(raw_v_t) & (raw_v_t > 0.0) & np.isfinite(raw_p_t), raw_v_t * raw_p_t, np.nan),
            )
            bt_vals = bar_turn[self.stock_ids]
            bt_mask = np.isfinite(bt_vals) & (bt_vals > 0.0)
            if bt_mask.any():
                bt_ids = self.sector_ids[bt_mask]
                bt_n = np.bincount(bt_ids, minlength=n_sec)
                bt_sum = np.bincount(bt_ids, weights=bt_vals[bt_mask], minlength=n_sec)
                turn_now = np.where(eligible & (bt_n >= 3), bt_sum / np.maximum(bt_n, 1), np.nan)
                if t > WINDOW:
                    with warnings.catch_warnings():
                        warnings.simplefilter('ignore', RuntimeWarning)
                        prev_med = np.nanmedian(self._sec_turn[:t], axis=0)
                    outlier = np.isfinite(turn_now) & np.isfinite(prev_med) & (prev_med > 0.0) & (turn_now > prev_med * 12.0)
                    turn_now = np.where(outlier, np.nan, turn_now)
                self._sec_turn[t] = turn_now
            else:
                self._sec_turn[t] = np.nan

            turn_hist = self._sec_turn[:t + 1]
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', RuntimeWarning)
                turn_cnt = np.sum(np.isfinite(turn_hist), axis=0)
                day_avg_turn = np.nanmean(turn_hist, axis=0)
                rec_turn = np.nanmean(self._sec_turn[max(0, t - 5):t + 1], axis=0)
            self.vol_ratio[t] = np.where(
                eligible & (turn_cnt >= 3) & np.isfinite(rec_turn) & np.isfinite(day_avg_turn) & (day_avg_turn > 0.0),
                np.clip(rec_turn / np.maximum(day_avg_turn, 1e-9), 0.05, 6.0),
                np.nan,
            )

            # 4) 资金流向强度 flow（优先使用真实保鲜量额，无量时用 VWAP/广度代理）
            turn_est = np.where(
                np.isfinite(a_asof) & (a_asof > 0.0),
                a_asof,
                np.where(np.isfinite(v_asof) & (v_asof > 0.0) & np.isfinite(p), v_asof * p, np.nan),
            )
            has_turn = np.isfinite(turn_est) & (turn_est > 0.0) & np.isfinite(change)
            if int(has_turn.sum()) >= min_market:
                signed_flow = np.where(
                    has_turn,
                    np.sign(change) * np.log1p(np.maximum(turn_est, 0.0) / 1e5) * np.minimum(np.abs(change) + 0.3, 4.0),
                    np.nan,
                )
                fvals = signed_flow[self.stock_ids]
                fmask = np.isfinite(fvals)
                f_ids = self.sector_ids[fmask]
                f_n = np.bincount(f_ids, minlength=n_sec)
                f_sum = np.bincount(f_ids, weights=fvals[fmask], minlength=n_sec)
                self.flow[t] = np.where(eligible & (f_n >= 4), f_sum / np.maximum(f_n, 1), np.nan)
            else:
                br_bias = (self.breadth[t] - 50.0) / 25.0
                self.flow[t] = np.where(eligible, np.nan_to_num(self.heat[t], nan=0.0) * 0.8 + br_bias * 0.5, np.nan)

            # 5) 迭代增速 accel (5 分钟 tide_level 或 cum_heat 差值，午后顺延早盘)
            prev_t = max(WINDOW, t - WINDOW)
            if prev_t < t:
                self.accel[t] = self.cum_heat[t] - self.cum_heat[prev_t]
            else:
                self.accel[t] = np.where(eligible, 0.0, np.nan)

            # 6) 持续能力 sustain（基于 VWAP 水平尺偏离>0.15% 且站上水尺占比>=55%，跨午休连续累计）
            if t > WINDOW:
                prev_sust = self.sustain[t - 1]
            else:
                prev_sust = np.zeros(n_sec, dtype=np.int16)
            pos_now = (
                eligible
                & np.isfinite(self.vwap_bias[t])
                & (self.vwap_bias[t] > 0.15)
                & np.isfinite(self.above_vwap_ratio[t])
                & (self.above_vwap_ratio[t] >= 55.0)
            )
            self.sustain[t] = np.where(pos_now, np.minimum(prev_sust + 1, 300), 0).astype(np.int16)
            self.structure.update(self, t, SPLIT if t >= SPLIT else 0, seen, MINUTES[t] * 60 + 59)
            self._update_anomaly_signals(
                t, p, d_open, day_chg, cum_rel, vb_stock, is_ol, is_gap_run,
                day_now, eligible, cum_v, cum_v_bars, v_asof, a_asof,
            )

        def _robust_peak(mat: np.ndarray, floor: float) -> float:
            fin = np.abs(mat[np.isfinite(mat)])
            if not fin.size:
                return floor
            q995 = float(np.percentile(fin, 99.5))
            hmax = float(fin.max())
            return max(floor, min(hmax, max(q995 * 1.05, floor)))

        self.day_peak = _robust_peak(self.heat, 0.8)
        self.heat_smooth_peak = _robust_peak(self.heat_smooth, 0.8)
        self.cum_peak = _robust_peak(self.cum_heat, 0.8)
        self.flow_peak = _robust_peak(self.flow, 1.0)
        self.vwap_peak = _robust_peak(self.vwap_bias, 1.5)
        self.tide_peak = _robust_peak(self.tide_level, 2.0)
        self.lift_peak = _robust_peak(self.lift, 1.5)
        self._calculated_through = self.latest
        self.dirty.clear()
        self.version += 1
        return True

    def _update_anomaly_signals(
        self, t, p, d_open, day_chg, cum_rel, vb_stock, is_ol, is_gap_run,
        day_now, eligible, cum_v, cum_v_bars, v_asof, a_asof,
    ) -> None:
        """在数据层因果定位四维异动特征：时间(光脚先手)+力度(超额锁仓)+量能(放量/前缩今放)+情绪(领航共振)。"""
        n_stk = len(self.codes)
        n_sec = len(self.groups)
        valid_stk = np.isfinite(p) & (p > 0.0) & np.isfinite(day_chg)

        # 1. 量能维：严格因果计算个股量比 stock_vol_ratio
        with np.errstate(divide='ignore', invalid='ignore'):
            bars_t = cum_v_bars[t]
            avg_v_today = np.where(bars_t > 0.0, cum_v[t] / np.maximum(bars_t, 1.0), np.nan)
            w0 = max(0, t - 6)
            if w0 > 0:
                rec_bars = bars_t - cum_v_bars[w0]
                rec_v = np.where(rec_bars > 0.0, (cum_v[t] - cum_v[w0]) / np.maximum(rec_bars, 1.0), np.nan)
            else:
                rec_v = avg_v_today
            prev_base = np.where(np.isfinite(self.prev_avg_bar_vol) & (self.prev_avg_bar_vol > 0.0), self.prev_avg_bar_vol, np.nan)
            if w0 >= 3:
                prior_bars = cum_v_bars[w0]
                prior_avg = np.where(prior_bars >= 2.0, cum_v[w0] / np.maximum(prior_bars, 1.0), np.nan)
                base_v = np.where(np.isfinite(prev_base), prev_base, prior_avg)
            else:
                base_v = prev_base
            svr_prev = np.where(
                np.isfinite(base_v) & (base_v > 0.0) & np.isfinite(avg_v_today),
                np.maximum(avg_v_today, np.nan_to_num(rec_v, nan=0.0)) / np.maximum(base_v, 1e-9),
                np.nan,
            )
            # 无昨日基准且早盘刚起步时，兜底用同槽相对量/额横截面中位数比
            turn_est = np.where(
                np.isfinite(v_asof) & (v_asof > 0.0),
                v_asof,
                np.where(np.isfinite(a_asof) & (a_asof > 0.0) & np.isfinite(p), a_asof / np.maximum(p, 1e-6), np.nan),
            )
            pos_turn = turn_est[np.isfinite(turn_est) & (turn_est > 0.0)]
            med_turn = float(np.median(pos_turn)) if len(pos_turn) >= 8 else float('nan')
            svr_cross = np.where(
                np.isfinite(turn_est) & np.isfinite(med_turn) & (med_turn > 0.0),
                turn_est / med_turn,
                np.nan,
            )
            svr = np.where(np.isfinite(svr_prev), svr_prev, svr_cross)
            svr = np.where(np.isfinite(svr), np.clip(svr, 0.1, 15.0), np.nan)
        self.stock_vol_ratio[t] = svr.astype(np.float32)

        # 2. 时间维（max 30）：光脚守低(Open≈Low) + 高开不回踩 + 板块内先发启动
        sf = self.structure.stock_first[t]
        broken_t = self.structure._broken[t]
        tier_t = self.structure.stock_tier[t]
        is_early = valid_stk & (sf >= 0) & (~broken_t) & ((sf <= 18) | (tier_t == 1))
        time_pts = (
            np.where(is_ol, 18.0, 0.0)
            + np.where(is_gap_run, 6.0, 0.0)
            + np.where(is_early, 6.0, 0.0)
        )

        # 3. 力度维（max 30）：相对市场超额 + 实体推升 + 站稳VWAP + 强势锁仓零回撤
        cum_alpha_safe = np.maximum(0.0, np.nan_to_num(cum_rel, nan=0.0))
        with np.errstate(divide='ignore', invalid='ignore'):
            intraday_body = np.where(np.isfinite(d_open) & (d_open > 0.0), (p / d_open - 1.0) * 100.0, 0.0)
        vb_safe = np.nan_to_num(vb_stock, nan=0.0)
        dd_t = np.nan_to_num(self.structure.stock_drawdown[t], nan=5.0)
        is_lock = valid_stk & (day_chg >= 6.5) & (dd_t <= 0.9) & (vb_safe > 0.0)
        lock_pts = np.where(is_lock, 6.0, np.where(valid_stk & (day_chg >= 2.0) & (dd_t <= 0.6) & (vb_safe >= 0.0), 3.5, 0.0))
        force_pts = (
            np.clip(cum_alpha_safe / 4.5, 0.0, 1.0) * 10.0
            + np.clip(np.maximum(0.0, intraday_body) / 4.0, 0.0, 1.0) * 8.0
            + np.clip((vb_safe + 0.1) / 1.5, 0.0, 1.0) * 6.0
            + lock_pts
        )

        # 4. 量能维得分（max 22）：放量异动 + 前尾盘缩量次日放量突破
        svr_safe = np.nan_to_num(svr, nan=1.0)
        is_vol_surge = valid_stk & np.isfinite(svr) & (svr >= 1.5)
        is_tail_shrink_break = (
            valid_stk
            & np.isfinite(self.prev_tail_vr) & (self.prev_tail_vr <= 0.85)
            & np.isfinite(svr) & (svr >= 1.3) & (day_chg > 0.3)
        )
        vol_pts = (
            np.where(np.isfinite(svr), np.clip((svr_safe - 1.0) / 2.2, 0.0, 1.0) * 14.0, 0.0)
            + np.where(is_tail_shrink_break, 8.0, 0.0)
        )

        # 5. 情绪维（max 18）+ 跨日多日水尺/破前高共振（max 8，与全系统融合/热点池口径贯通）
        stk_sec_cnt = np.bincount(self.stock_ids, minlength=n_stk)
        sec_dp_safe = np.nan_to_num(day_now, nan=0.0)
        sec_olr_safe = np.nan_to_num(self.open_low_ratio[t], nan=0.0)
        stk_sec_dp = np.bincount(self.stock_ids, weights=sec_dp_safe[self.sector_ids], minlength=n_stk) / np.maximum(stk_sec_cnt, 1)
        stk_sec_olr = np.bincount(self.stock_ids, weights=sec_olr_safe[self.sector_ids], minlength=n_stk) / np.maximum(stk_sec_cnt, 1)
        rel_sec = np.where(valid_stk, day_chg - stk_sec_dp, 0.0)
        mkt_up = float(self.market_up_ratio[t]) if np.isfinite(self.market_up_ratio[t]) else 50.0
        is_sent_lead = valid_stk & (
            ((mkt_up < 55.0) & is_ol & (day_chg >= 1.0) & (vb_safe > 0.0))
            | ((rel_sec >= 2.0) & (is_ol | is_lock) & (stk_sec_olr >= 8.0))
        )
        sent_pts = (
            np.clip(np.maximum(0.0, rel_sec) / 4.0, 0.0, 1.0) * 8.0
            + np.clip(stk_sec_olr / 25.0, 0.0, 1.0) * 5.0
            + np.where(is_sent_lead, 5.0, 0.0)
        )
        mv_anchor = np.maximum(np.nan_to_num(self.vwap_3d, nan=0.0), np.nan_to_num(self.vwap_5d, nan=0.0))
        above_mv = valid_stk & (mv_anchor > 0.0) & (p >= mv_anchor)
        break_ph = valid_stk & np.isfinite(self.prev_high) & (self.prev_high > 0.0) & (p >= self.prev_high)
        struct_cross_pts = np.where(above_mv, 4.0, 0.0) + np.where(break_ph, 4.0, 0.0)

        raw_anom = time_pts + force_pts + vol_pts + sent_pts + struct_cross_pts
        weak_break = broken_t | (tier_t == 5) | (np.isfinite(d_open) & (d_open > 0.0) & (p < d_open * 0.992) & (vb_safe < -0.5))
        raw_anom = np.where(weak_break, raw_anom * 0.25, raw_anom)
        self.stock_anomaly[t] = np.where(valid_stk, np.clip(raw_anom, 0.0, 100.0), np.nan).astype(np.float32)

        flags = (
            is_ol.astype(np.uint8)
            | (is_vol_surge.astype(np.uint8) << 1)
            | (is_tail_shrink_break.astype(np.uint8) << 2)
            | (is_early.astype(np.uint8) << 3)
            | (is_lock.astype(np.uint8) << 4)
            | (is_sent_lead.astype(np.uint8) << 5)
            | ((above_mv | break_ph).astype(np.uint8) << 6)
        )
        self.stock_anomaly_flags[t] = np.where(valid_stk, flags, 0).astype(np.uint8)

        # 6. 板块四维异动聚集分 sector_anomaly (光脚共振 + 板块放量 + 前尾盘缩量 + 站稳水尺 + 龙头异动强度)
        anom_vals = np.where(valid_stk, self.stock_anomaly[t], np.float32(-np.inf))
        max_anom = self.sector_max(anom_vals[self.stock_ids], default=-np.inf)
        max_anom = np.where(np.isfinite(max_anom), max_anom, 0.0)
        vr_s = np.nan_to_num(self.vol_ratio[t], nan=1.0)
        abv_s = np.nan_to_num(self.above_vwap_ratio[t], nan=50.0)
        pt_s = np.nan_to_num(self.prev_tail_shrink_ratio, nan=0.0)
        acc_s = np.nan_to_num(self.accel[t], nan=0.0)
        sec_anom = (
            0.38 * max_anom
            + 20.0 * np.clip(sec_olr_safe / 28.0, 0.0, 1.0)
            + 16.0 * np.clip((vr_s - 0.9) / 1.8, 0.0, 1.0)
            + 10.0 * np.clip(pt_s / 55.0, 0.0, 1.0)
            + 8.0 * np.clip((abv_s - 45.0) / 45.0, 0.0, 1.0)
            + 8.0 * np.clip(acc_s / 1.2, 0.0, 1.0)
        )
        self.sector_anomaly[t] = np.where(eligible, np.clip(sec_anom, 0.0, 100.0), np.nan).astype(np.float32)

    def snapshot(self, include_heavy: bool = True):
        # 轻量矩阵每次安全拷贝；只读大矩阵按 version 复用只读副本。
        if include_heavy and (self._cached_heavy_mats is None or self._cached_snap_version != self.version):
            mats = {
                **self.structure.snapshot(),
                'strength': self.strength.copy(),
                'cum_strength': self.cum_strength.copy(),
                'day_pct_stock': self.day_pct_stock.copy(),
                'vwap_bias_stock': self.vwap_bias_stock.copy(),
                'open_low_stock': self.open_low_stock.copy(),
                'stock_vol_ratio': self.stock_vol_ratio.copy(),
                'stock_anomaly': self.stock_anomaly.copy(),
                'stock_anomaly_flags': self.stock_anomaly_flags.copy(),
                'prices': self.prices.copy(),
                'volumes': self.volumes.copy(),
                'amounts': self.amounts.copy(),
            }
            for arr in mats.values():
                arr.setflags(write=False)
            self._cached_heavy_mats = mats
            self._cached_snap_version = self.version
        heavy = self._cached_heavy_mats if include_heavy and self._cached_heavy_mats is not None else {}
        return dict(
            day=self.day,
            roster=self.roster,
            sectors=self.sectors,
            sector_kinds=self.sector_kinds,
            groups=self.groups,
            stock_ids=self.stock_ids,
            sector_ids=self.sector_ids,
            codes=self.codes,
            names=self.names,
            sizes=self.sizes,
            latest=self.latest,
            last_quote=self.last_quote,
            live=self.live_count,
            start=self.start,
            version=self.version,
            day_peak=self.day_peak,
            heat_smooth_peak=self.heat_smooth_peak,
            cum_peak=self.cum_peak,
            flow_peak=self.flow_peak,
            vwap_peak=self.vwap_peak,
            tide_peak=self.tide_peak,
            lift_peak=self.lift_peak,
            prev_high=self.prev_high.copy(),
            vwap_3d=self.vwap_3d.copy(),
            vwap_5d=self.vwap_5d.copy(),
            day_open=self.day_open.copy(),
            prev_tail_vr=self.prev_tail_vr.copy(),
            prev_tail_shrink_ratio=self.prev_tail_shrink_ratio.copy(),
            market_valid=self.market_valid.copy(),
            market_up_ratio=self.market_up_ratio.copy(),
            heat=self.heat.copy(),
            heat_smooth=self.heat_smooth.copy(),
            cum_heat=self.cum_heat.copy(),
            day_pct=self.day_pct.copy(),
            tide_level=self.tide_level.copy(),
            vwap_bias=self.vwap_bias.copy(),
            above_vwap_ratio=self.above_vwap_ratio.copy(),
            above_multi_vwap=self.above_multi_vwap.copy(),
            open_low_ratio=self.open_low_ratio.copy(),
            sector_anomaly=self.sector_anomaly.copy(),
            lift=self.lift.copy(),
            vol_ratio=self.vol_ratio.copy(),
            breadth=self.breadth.copy(),
            accel=self.accel.copy(),
            flow=self.flow.copy(),
            sustain=self.sustain.copy(),
            count=self.count.copy(),
            strength=heavy.get('strength'),
            cum_strength=heavy.get('cum_strength'),
            day_pct_stock=heavy.get('day_pct_stock'),
            vwap_bias_stock=heavy.get('vwap_bias_stock'),
            open_low_stock=heavy.get('open_low_stock'),
            stock_vol_ratio=heavy.get('stock_vol_ratio'),
            stock_anomaly=heavy.get('stock_anomaly'),
            stock_anomaly_flags=heavy.get('stock_anomaly_flags'),
            prices=heavy.get('prices'),
            volumes=heavy.get('volumes'),
            amounts=heavy.get('amounts'),
            minutes=MINUTES,
            **{key: heavy.get(key) for key in (
                'stock_score', 'stock_first', 'stock_phase', 'stock_support', 'stock_trigger',
                'stock_drawdown', 'stock_setup_vwap', 'stock_wave',
                'sector_score', 'sector_first', 'sector_phase', 'sector_peers',
                'stock_structure', 'stock_timing', 'stock_tier',
                'sector_structure', 'sector_timing', 'sector_tier',
                'sector_lead', 'sector_follow',
            )},
        )


def _extract_frame_subset(frame: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if frame is None or getattr(frame, 'empty', True):
        return None
    cols = [
        c
        for c in (
            'ticktime', 'trade', 'close', 'price', 'open', 'low', 'high',
            'volume', 'vol', 'amount', 'trade_date', 'last_close', 'lastp1d', 'llastp', 'pre_close',
        )
        if c in frame.columns
    ]
    if 'ticktime' not in cols:
        return None
    sub = frame[cols].copy()
    sub.attrs = dict(getattr(frame, 'attrs', {}) or {})
    return sub


class TideSource:
    """一个窗口一个工作者。文件版本与行情版本各自去重。"""

    def __init__(self, root=None, cache_path=None, include_industry: bool = True, include_signals: bool = True):
        self.root = root
        self.path = cache_path
        self.include_industry = bool(include_industry)
        self.include_signals = bool(include_signals)
        self.signature = self.model = self.last_frame = None
        self.cache = {}
        self.days = ()
        self._industry_map: Optional[Dict[str, str]] = None
        self._signals = TideSignalSource()
        self._live_frames_by_day: Dict[str, List[Tuple[pd.DataFrame, float]]] = {}

    def release_memory(self) -> None:
        """关闭窗口时释放大矩阵与缓存引用，下次打开自动重新加载。"""
        self.cache = {}
        self.signature = None
        self.model = None
        self.last_frame = None
        self._signals = TideSignalSource()
        self._live_frames_by_day.clear()

    def _get_industry_map(self) -> Dict[str, str]:
        if not self.include_industry:
            return {}
        if self._industry_map is None:
            self._industry_map = read_industry_map()
        return self._industry_map

    def _remember_live_frame(self, day: str, frame: pd.DataFrame, now: float) -> None:
        sub = _extract_frame_subset(frame)
        if sub is None:
            return
        buf = self._live_frames_by_day.setdefault(day, [])
        buf.append((sub, float(now)))
        if len(buf) > 4:
            del buf[:-4]

    def refresh(self, requested, frame=None, force_snapshot: bool = False, *, now_ts=None, publish=True):
        now = time.time() if now_ts is None else float(now_ts)
        today = time.strftime('%Y-%m-%d', time.localtime(now))
        try:
            from JohnsonUtil import commonTips as cct

            today_is_trade_day = bool(cct.get_day_istrade_date(today))
            latest_trade_day = today if today_is_trade_day else cct.get_last_trade_date(today)
            if hasattr(latest_trade_day, 'strftime'):
                latest_trade_day = latest_trade_day.strftime('%Y-%m-%d')
            latest_trade_day = str(latest_trade_day).strip()[:10]
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', latest_trade_day) or not cct.get_day_istrade_date(latest_trade_day):
                raise ValueError(f'无效的系统最近交易日: {latest_trade_day!r}')
        except Exception as exc:
            raise RuntimeError(f'系统交易日历判定失败: {exc}') from exc
        path = self.path or default_cache_path()
        signature = None
        if path and Path(path).is_file():
            stat = Path(path).stat()
            signature = (path, stat.st_size, stat.st_mtime_ns)
        reload = signature != self.signature
        if reload:
            cache = load_minute_cache(path) if signature else {}
            if signature and not cache:
                raise ValueError('分钟缓存暂不可读，等待刷新')
            dates = set()
            for arr in cache.values():
                if len(arr) > 1:
                    dates.update(np.unique((arr['time'].astype(np.int64) + 28800) // 86400).tolist())
            self.cache = cache
            self.days = tuple((date(1970, 1, 1) + timedelta(days=d)).isoformat() for d in sorted(dates, reverse=True))
            self.signature = signature
        dates = tuple(
            day for day in self.days
            if day <= latest_trade_day and cct.get_day_istrade_date(day)
        )
        if today_is_trade_day and frame is not None and not frame.empty and 'ticktime' in frame and today not in dates:
            declared = str(frame.attrs.get('trade_date', ''))[:10]
            dated = pd.Series(frame['ticktime']).astype(str).str.startswith(today).any()
            if declared == today or dated:
                dates = (today, *dates)
        if today_is_trade_day and frame is not None and not frame.empty and 'ticktime' in frame:
            self._remember_live_frame(today, frame, now)

        day = requested if requested in dates else (dates[0] if dates else latest_trade_day)
        new = self.model is None or day != self.model.day or reload
        if new:
            app_root = self.root or get_app_root()
            members, roster = read_members(app_root, day)
            prev_anchors = read_prev_anchors(app_root, day)
            self.model = TideDay(
                day,
                members,
                roster,
                industry_map=self._get_industry_map(),
                prev_anchors=prev_anchors,
            )
            self.last_frame = None
        model = self.model
        if new:
            model.import_cache(self.cache)
            for hist_frame, hist_now in self._live_frames_by_day.get(day, ()):
                model.import_frame(hist_frame, hist_now)
        if day == today and frame is not None:
            model.import_frame(frame, now)
            self.last_frame = frame
        changed = model.calculate()
        if not publish:
            return dates, None
        prior_signals = self._signals.events
        try:
            signals = (self._signals.read(self.root or get_app_root(), day, model.start + 86400)
                       if self.include_signals else {})
        except OSError as exc:
            warnings.warn(f'潮汐信号分片暂不可读 {day}: {exc}', RuntimeWarning)
            signals = prior_signals if self._signals.day == day else {}
        if new or changed or force_snapshot or signals is not prior_signals:
            snapshot = model.snapshot()
            snapshot['signals'] = signals
            return dates, snapshot
        return dates, None
