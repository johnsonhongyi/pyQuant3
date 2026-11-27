# -*- coding: utf-8 -*-
"""分钟级板块截面，行情读取及计算均由单个后台任务持有。"""
from __future__ import annotations

import gzip
import json
import re
import time
import zlib
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from ats.fusion.replay import MINUTE_PUBLICATION_LAG, day_bounds, default_cache_path, load_minute_cache
from sys_utils import get_app_root


MINUTES = np.r_[570:691, 780:901]
SPLIT = 121
WINDOW = 5
MAX_AGE = 300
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


def minute_label(index):
    minute = int(MINUTES[index])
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
    def __init__(self, day, members, roster, industry_map: Optional[Dict[str, str]] = None):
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

        shape = (len(MINUTES), len(self.codes))
        self.raw = np.full(shape, np.nan, dtype=np.float32)
        self.raw_vol = np.full(shape, np.nan, dtype=np.float32)
        self.raw_amt = np.full(shape, np.nan, dtype=np.float32)
        self.stamps = np.full(shape, -1, dtype=np.int32)
        self.latest = -1
        self.last_quote = -1
        self.live_count = 0
        self.dirty = set()
        self.version = 0
        self.day_peak = 0.8
        self._cached_snap_version = -1
        self._cached_heavy_mats: Optional[Dict[str, np.ndarray]] = None

        self.strength = np.full(shape, np.nan, dtype=np.float32)
        self.prices = self.raw.copy()
        self.volumes = self.raw_vol
        self.amounts = self.raw_amt

        small = (len(MINUTES), len(self.groups))
        self.heat = np.full(small, np.nan, dtype=np.float32)
        self.breadth = self.heat.copy()
        self.count = np.zeros(small, dtype=np.int32)
        self.market_valid = np.zeros(len(MINUTES), dtype=np.int32)

    def insert(self, stock, seconds, prices, observed=None, volumes=None, amounts=None):
        # seconds 是可见时刻。缓存的 OHLC 收盘价按原始 bar 分钟末检查时效。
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
            & (seconds - observed <= MAX_AGE)
            & ((minutes < 720) == (observed // 60 < 720))
        )
        slots, stock = slots[valid], stock[valid]
        obs, px = observed[valid], prices[valid]
        vol_arr = np.asarray(volumes, dtype=np.float64)[valid] if volumes is not None else None
        amt_arr = np.asarray(amounts, dtype=np.float64)[valid] if amounts is not None else None

        changed = obs > self.stamps[slots, stock]
        slots, stock, obs, px = slots[changed], stock[changed], obs[changed], px[changed]
        if not len(slots):
            return 0
        self.raw[slots, stock], self.stamps[slots, stock] = px, obs
        if vol_arr is not None:
            v_chg = vol_arr[changed]
            v_ok = np.isfinite(v_chg) & (v_chg >= 0.0)
            if v_ok.any():
                self.raw_vol[slots[v_ok], stock[v_ok]] = v_chg[v_ok]
        if amt_arr is not None:
            a_chg = amt_arr[changed]
            a_ok = np.isfinite(a_chg) & (a_chg >= 0.0)
            if a_ok.any():
                self.raw_amt[slots[a_ok], stock[a_ok]] = a_chg[a_ok]

        self.latest = max(self.latest, int(slots.max()))
        self.last_quote = max(self.last_quote, int(obs.max()))
        self.dirty.update(np.unique(slots).tolist())
        return len(slots)

    def import_cache(self, cache):
        for i, code in enumerate(self.codes):
            arr = cache.get(code)
            if arr is None or len(arr) < 2:
                continue
            times = arr['time']
            a, b = np.searchsorted(times, (self.start, self.start + 86400))
            if b - a < 2:
                continue
            secs = times[a:b].astype(np.int64) - self.start
            names = arr.dtype.names or ()
            vols = arr['volume'][a:b - 1].astype(np.float64) if 'volume' in names else None
            amts = None
            amt_field = 'amount_yuan' if 'amount_yuan' in names else ('amount' if 'amount' in names else None)
            if amt_field:
                raw_amts = arr[amt_field][a:b - 1].astype(np.float64)
                valid_amt = np.isfinite(raw_amts) & (raw_amts >= 0.0)
                if amt_field == 'amount' and vols is not None and 'low' in names and 'high' in names:
                    lows = arr['low'][a:b - 1].astype(np.float64)
                    highs = arr['high'][a:b - 1].astype(np.float64)
                    unit_px = np.divide(raw_amts, np.maximum(vols, 1e-9))
                    valid_amt &= ((vols == 0.0) & (raw_amts == 0.0)) | (
                        (vols > 0.0) & (unit_px >= lows * 0.95) & (unit_px <= highs * 1.05)
                    )
                amts = np.where(valid_amt, raw_amts, np.nan)
            # 同一交易日后续采样才确认上一根；不在午后重放早盘尾笔。
            self.insert(
                np.full(b - a - 1, i),
                secs[1:] + MINUTE_PUBLICATION_LAG,
                arr['close'][a:b - 1],
                secs[:-1] + 59,
                volumes=vols,
                amounts=amts,
            )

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
        vol_col = next((c for c in ('volume', 'vol') if c in frame), None)
        vols = pd.to_numeric(frame[vol_col], errors='coerce').to_numpy()[good] if vol_col else None
        amts = pd.to_numeric(frame['amount'], errors='coerce').to_numpy()[good] if 'amount' in frame else None
        added = self.insert(indices[good], secs[good], px[good], volumes=vols, amounts=amts)
        self.live_count += added
        return added

    def _asof(self, slot):
        begin = max(0 if slot < SPLIT else SPLIT, slot - MAX_AGE // 60)
        stamps = self.stamps[begin:slot + 1]
        indices = stamps.argmax(axis=0)
        cols = np.arange(len(self.codes))
        seen = stamps[indices, cols]
        prices = self.raw[begin + indices, cols]
        return np.where((MINUTES[slot] * 60 + 59 - seen <= MAX_AGE) & (seen >= 0), prices, np.nan), seen

    def _min_market_coverage(self) -> int:
        n_total = len(self.codes)
        if n_total < 30:
            return max(3, int(np.ceil(n_total * 0.5)))
        return max(30, int(n_total * 0.15))

    def _clear_slot_outputs(self, slot: int, valid_cnt: int = 0) -> None:
        self.strength[slot] = np.nan
        self.heat[slot] = np.nan
        self.breadth[slot] = np.nan
        self.count[slot] = 0
        self.market_valid[slot] = int(valid_cnt)

    def calculate(self):
        if not self.dirty:
            return False
        slots = sorted({t for s in self.dirty for t in range(s, min(self.latest + 1, s + WINDOW + MAX_AGE // 60 + 1))})
        self.dirty.clear()
        min_market = self._min_market_coverage()
        for t in slots:
            p, seen = self._asof(t)
            self.prices[t] = p
            if t % SPLIT < WINDOW:
                self._clear_slot_outputs(t, 0)
                continue
            base, prev = self._asof(t - WINDOW)
            change = np.where((seen > prev) & np.isfinite(p) & np.isfinite(base) & (base > 0), (p / base - 1) * 100, np.nan)
            valid = np.isfinite(change)
            valid_cnt = int(valid.sum())
            if not valid.any() or valid_cnt < min_market:
                self._clear_slot_outputs(t, valid_cnt)
                continue
            relative = change - change[valid].mean(dtype=np.float64)
            self.strength[t] = relative
            self.market_valid[t] = valid_cnt
            values = relative[self.stock_ids]
            mask = np.isfinite(values)
            ids = self.sector_ids[mask]
            n = np.bincount(ids, minlength=len(self.groups))
            sums = np.bincount(ids, weights=values[mask], minlength=len(n))
            up = np.bincount(ids, weights=(change[self.stock_ids[mask]] > 0), minlength=len(n))
            eligible = (n >= 8) & (n >= self.sizes * 0.7)
            self.heat[t] = np.where(eligible, sums / np.maximum(n, 1), np.nan)
            self.breadth[t] = np.where(eligible, 100 * up / np.maximum(n, 1), np.nan)
            self.count[t] = n
        finite_heat = np.abs(self.heat[np.isfinite(self.heat)])
        if finite_heat.size:
            q995 = float(np.percentile(finite_heat, 99.5))
            hmax = float(finite_heat.max())
            self.day_peak = max(0.8, min(hmax, max(q995 * 1.05, 0.8)))
        else:
            self.day_peak = 0.8
        self.version += 1
        return True

    def snapshot(self, include_heavy: bool = True):
        # 轻量热表每次安全拷贝 (<0.5MB)；只读大矩阵按 version 复用只读副本，避免无谓拷贝 ~25MB。
        if include_heavy and (self._cached_heavy_mats is None or self._cached_snap_version != self.version):
            mats = {
                'strength': self.strength.copy(),
                'prices': self.prices.copy(),
                'volumes': self.raw_vol.copy(),
                'amounts': self.raw_amt.copy(),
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
            codes=self.codes,
            names=self.names,
            sizes=self.sizes,
            latest=self.latest,
            last_quote=self.last_quote,
            live=self.live_count,
            start=self.start,
            version=self.version,
            day_peak=self.day_peak,
            market_valid=self.market_valid.copy(),
            heat=self.heat.copy(),
            breadth=self.breadth.copy(),
            count=self.count.copy(),
            strength=heavy.get('strength'),
            prices=heavy.get('prices'),
            volumes=heavy.get('volumes'),
            amounts=heavy.get('amounts'),
        )


def _extract_frame_subset(frame: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if frame is None or getattr(frame, 'empty', True):
        return None
    cols = [c for c in ('ticktime', 'trade', 'close', 'price', 'volume', 'vol', 'amount', 'trade_date') if c in frame.columns]
    if 'ticktime' not in cols:
        return None
    sub = frame[cols].copy()
    sub.attrs = dict(getattr(frame, 'attrs', {}) or {})
    return sub


class TideSource:
    """一个窗口一个工作者。文件版本与行情版本各自去重。"""

    def __init__(self, root=None, cache_path=None, include_industry: bool = True):
        self.root = root
        self.path = cache_path
        self.include_industry = bool(include_industry)
        self.signature = self.model = self.last_frame = None
        self.cache = {}
        self.days = ()
        self._industry_map: Optional[Dict[str, str]] = None
        self._live_frames_by_day: Dict[str, List[Tuple[pd.DataFrame, float]]] = {}

    def release_memory(self) -> None:
        """关闭窗口时释放大矩阵与缓存引用，下次打开自动重新加载。"""
        self.cache = {}
        self.signature = None
        self.model = None
        self.last_frame = None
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

    def refresh(self, requested, frame=None, force_snapshot: bool = False):
        now = time.time()
        today = time.strftime('%Y-%m-%d', time.localtime(now))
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
        dates = self.days
        if frame is not None and not frame.empty and 'ticktime' in frame and today not in dates:
            declared = str(frame.attrs.get('trade_date', ''))[:10]
            dated = pd.Series(frame['ticktime']).astype(str).str.startswith(today).any()
            if declared == today or dated:
                dates = (today, *dates)
        if frame is not None and not frame.empty and 'ticktime' in frame:
            self._remember_live_frame(today, frame, now)

        day = requested or (dates[0] if dates else today)
        new = self.model is None or day != self.model.day or reload
        if new:
            members, roster = read_members(self.root or get_app_root(), day)
            self.model = TideDay(day, members, roster, industry_map=self._get_industry_map())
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
        return dates, model.snapshot() if (new or changed or force_snapshot) else None
